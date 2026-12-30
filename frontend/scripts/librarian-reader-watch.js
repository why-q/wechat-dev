
    function watchReaderMessages(dlg,form,list,body,anchor,caseId,data){
      if(!form)return;
      const snapshot=form.querySelector('input[name="reader_event_snapshot"]');
      if(!snapshot)return;
      const header=dlg.querySelector('.inbox-history-head-main')||dlg.querySelector('.inbox-history-head div');
      const bar=mkEl('div','inbox-history-meta reply-updates');
      const notice=mkEl('span','inbox-history-summary');
      notice.setAttribute('role','status');
      const jump=mkEl('button','button button--quiet button--xs','查看新消息');
      jump.type='button';
      bar.appendChild(notice);bar.appendChild(jump);
      bar.hidden=true;header.appendChild(bar);
      let count=0, timer, stopped=false;
      const pending=new Map();
      const controller=new AbortController();
      function stop(){
        stopped=true;clearTimeout(timer);controller.abort();
        dlg.removeEventListener('close',stop);
        if(dlg.stopReaderWatch===stop)dlg.stopReaderWatch=null;
        bar.remove();
        if(!data){list.remove();snapshot.value='0';}
      }
      dlg.stopReaderWatch=stop;
      dlg.addEventListener('close',stop);
      function status(error){
        const label=count?'收到 '+count+' 条新消息':'';
        const text=[label,error].filter(Boolean).join('。');
        if(notice.textContent!==text)notice.textContent=text;
        bar.hidden=!text;jump.hidden=!count;
      }
      jump.addEventListener('click',()=>list.lastElementChild.scrollIntoView({block:'nearest'}));
      function append(update){
        anchor=update.anchor;
        const atEnd=body.scrollHeight-body.clientHeight-body.scrollTop<32;
        const previous=Number(snapshot.value);
        let latest=previous;
        for(const item of update.items){
          const old=pending.get(item.seq);
          const loading=item.attachment&&item.attachment.fetch_status==='pending';
          if(item.seq<=previous&&(!old||loading))continue;
          item.is_current=false;
          const row=historyItem(item,data&&data.reply);
          if(old){
            const media=old.querySelector('.msg-media-wrap'), replacement=row.querySelector('.msg-media-wrap');
            if(replacement)media.replaceWith(replacement);else media.remove();
            pending.delete(item.seq);
          }else{
            list.appendChild(row);count++;
            latest=Math.max(latest,item.seq);
            if(loading)pending.set(item.seq,row);
          }
        }
        status();
        if(latest===previous)return;
        snapshot.value=String(latest);
        if(data){
          const summary=histMeta.querySelector('.inbox-history-summary');
          if(summary)summary.textContent='共 '+list.querySelectorAll('.inbox-history-item--reader').length+' 条读者消息 · '+list.children.length+' 条记录';
        }
        if(atEnd)body.scrollTop=body.scrollHeight;
      }
      async function poll(){
        if(stopped||!dlg.open||!form.isConnected){stop();return;}
        if(!document.hidden&&!histReplying){
          let after=Number(snapshot.value);
          for(const seq of pending.keys())after=Math.min(after,seq-1);
          const url='/dashboard/librarian/reply-updates?event_seq='+anchor+'&after_seq='+after+(caseId?'&case_id='+caseId:'');
          try{
            const res=await fetch(url,{credentials:'same-origin',cache:'no-store',signal:controller.signal,headers:{'X-Requested-With':'fetch'}});
            if(stopped)return;
            if([401,403,404].includes(res.status)){
              status('无法继续更新，请保留草稿并刷新页面');return;
            }
            if(!res.ok)throw new Error('http '+res.status);
            if(res.status===204)status();
            else{
              const update=await res.json();
              if(!stopped&&!histReplying&&dlg.open&&form.isConnected)append(update);
            }
          }catch(err){if(!stopped)status('新消息同步中断，正在重试');}
        }
        if(!stopped)timer=setTimeout(poll,2000);
      }
      timer=setTimeout(poll,2000);
    }
