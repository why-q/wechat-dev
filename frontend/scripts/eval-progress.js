(function(){
    var timer=null,stopped=true,gen=0;
    function stop(){
        stopped=true;
        gen+=1;
        if(timer){clearTimeout(timer);timer=null;}
    }

    function start(){
        stop();
        var box=document.getElementById('eval-live-progress');
        if(!box||box.getAttribute('data-running')!=='1')return;
        stopped=false;
        var myGen=gen;
        var bar=document.getElementById('eval-prog-bar');
        var lbl=document.getElementById('eval-prog-label');
        var tm=document.getElementById('eval-prog-time');
        var ps=document.getElementById('eval-prog-pass');
        var fl=document.getElementById('eval-prog-fail');
        var inf=document.getElementById('eval-prog-infra');
        var lst=document.getElementById('eval-prog-last');
        var fd=document.getElementById('eval-prog-feed');
        function mk(tag,cls,txt){
            var el=document.createElement(tag);
            if(cls)el.className=cls;
            if(txt!==undefined)el.textContent=String(txt);
            return el;
        }
        function badgeCls(st){
            return st==='pass'?'badge good':(st==='infra_error'?'badge ochre':'badge urgent');
        }
        function badgeTxt(st){
            return st==='pass'?'PASS':(st==='infra_error'?'INFRA':'FAIL');
        }
        function render(j){
            var done=Number(j.completed||0),tot=Number(j.total_cases||0),pct=Number(j.pct||0);
            if(bar)bar.style.setProperty('--w',Math.max(0,Math.min(100,pct)).toFixed(1)+'%');
            if(lbl)lbl.textContent='已完成 '+done+' / '+tot+' 题（'+pct.toFixed(1)+'%）';
            var elap=Number(j.elapsed_seconds||0).toFixed(1);
            var eta=(j.eta_seconds!==null&&j.eta_seconds!==undefined)?' · 预计剩余约 '+Math.max(0,Math.round(Number(j.eta_seconds)))+'s':' · 计算预计耗时中…';
            if(tm)tm.textContent='已耗时 '+elap+'s'+eta;
            if(ps)ps.textContent='通过 '+Number(j.passed||0);
            if(fl)fl.textContent='失败 '+Number(j.failed||0);
            if(inf){
                var ic=Number(j.infra_errors||0);
                inf.textContent='infra_error '+ic;
                inf.className=ic>0?'badge urgent':'badge muted';
            }
            if(lst){
                lst.textContent=j.current_case_id?('最近完成：'+j.current_case_id+' · '+(j.current_question||'')+'（'+(j.last_stage_path||
                '完成')+'）'):'正在初始化模型客户端与隔离临时 SQLite…';
            }
            if(fd&&Array.isArray(j.recent_events)&&j.recent_events.length){
                var expanded=new Set();
                for(var li of fd.children){
                    var item=li.firstChild;
                    if(item&&item.open)expanded.add(item.id);
                }
                while(fd.firstChild)fd.removeChild(fd.firstChild);
                j.recent_events.slice(0,8).forEach(function(ev){
                    var li=mk('li'),row=mk('details','compact-item'),head=mk('summary'),label=mk('span');
                    row.id='eval-recent-'+String(ev.case_id||'');
                    row.open=expanded.has(row.id);
                    var q=ev.question||'（无文本）';
                    label.appendChild(mk('span',badgeCls(ev.status),badgeTxt(ev.status)));
                    label.appendChild(mk('span','',' '+(ev.case_id||'')+' · '+q));
                    head.appendChild(label);
                    row.appendChild(head);
                    var body=mk('div','compact-body');
                    body.appendChild(mk('div','',q));
                    var ms=(ev.duration_ms!==null&&ev.duration_ms!==undefined)?Math.round(Number(ev.duration_ms))+' ms':'—';
                    body.appendChild(mk('span','panel-note',(ev.stage_path||'—')+' · '+ms));
                    row.appendChild(body);
                    li.appendChild(row);
                    fd.appendChild(li);
                });
            }
        }
        function schedule(){if(!stopped&&myGen===gen){timer=setTimeout(poll,1500);}}
        function poll(){
            if(stopped||myGen!==gen)return;
            fetch('/dashboard/eval/status',{credentials:'same-origin',cache:'no-store'})
            .then(function(r){
                if(myGen!==gen)return null;
                if(r.status===401||r.status===403||r.status===404){stop();return null;}
                return r.ok?r.json():null;
            })
            .then(function(d){
                if(stopped||myGen!==gen)return;
                if(!d){schedule();return;}
                if(d.running&&d.job){render(d.job);schedule();return;}
                stop();
                if(d.job&&d.job.status==='failed'){
                    var errQ=d.job.error?('&msg='+encodeURIComponent(String(d.job.error).slice(0,160))):'';
                    location.href='/dashboard/eval?tab=runs&result=eval-failed'+errQ;
                    return;
                }
                var rid=d.latest_report_id?('&report_id='+encodeURIComponent(d.latest_report_id)):'';
                location.href='/dashboard/eval?tab=runs&result=eval-done'+rid;
            }).catch(function(){if(!stopped&&myGen===gen)schedule();});
        }
        poll();
    }
    if(typeof window!=='undefined'&&window.addEventListener){
        window.addEventListener('dashboard:content-swapped',start);
        window.addEventListener('change',function(e){
            var input=e.target;
            if(input.id==='eval-case-msg-type')input.form.elements.namedItem('question').required=input.value==='text';
        });
    }
    start();
})();
