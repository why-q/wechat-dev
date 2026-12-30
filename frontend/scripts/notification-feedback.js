
    function checkMyFeedback(d,canNotify){
      const revision=d.staff_feedback_revision;
      if(!Number.isSafeInteger(revision))return;
      const unread=d.staff_feedback_unread_reply_count>0;
      const last=readIntCursor(feedbackKey);
      if(unread && revision>0 && (last===null || revision>last) && feedbackRevision!==revision){
        writeStore(feedbackKey,revision);
        if(canNotify){
          const title='问题反馈有更新',body='管理员已回复或更新处理状态，请查看我的反馈记录。';
          const target='/dashboard/staff-feedback';
          fireNativeNotification(title,body,{tag:feedbackKey,targetUrl:target});
          showToast({kind:'inbound',badgeText:'问题反馈',title:title,body:body,targetUrl:target,linkText:'查看反馈 →'});
        }
      }
      const panel=document.querySelector('.sfb-list-panel');
      if(!panel || (feedbackRevision===null && !unread)){
        feedbackRevision=revision;
        return;
      }
      if(document.hidden || refreshingFeedback || feedbackRevision===revision)return;
      refreshingFeedback=true;
      const url=location.href;
      fetch(url,{
        credentials:'same-origin',
        cache:'no-store',
        headers:{'X-Requested-With':'staff-feedback-refresh'},
      }).then(r=>r.ok?r.text():null).then(text=>{
        if(!text || url!==location.href || !panel.isConnected)return;
        const next=new DOMParser().parseFromString(text,'text/html');
        if(notificationScope && next.getElementById('dashboard-notif-bar')?.getAttribute('data-notification-scope')!==notificationScope)return;
        const list=next.querySelector('.sfb-list-panel');
        const tabs=next.querySelector('nav[aria-label="反馈状态筛选"]');
        if(!list || !tabs || !next.querySelector('.sfb-composer-panel'))return;
        for(const item of panel.querySelectorAll('details.compact-item[open][id]')){
          const refreshedItem=next.getElementById(item.id);
          if(refreshedItem)refreshedItem.open=true;
        }
        panel.replaceWith(list);
        document.querySelector('nav[aria-label="反馈状态筛选"]').replaceWith(tabs);
        feedbackRevision=revision;
        updateStaffFeedbackBadge(list.getAttribute('data-unread-reply-count'));
      }).catch(()=>{}).finally(()=>{refreshingFeedback=false;});
    }
    window.addEventListener('dashboard:content-swapped',()=>{
      const panel=document.querySelector('.sfb-list-panel[data-unread-reply-count]');
      if(panel)updateStaffFeedbackBadge(panel.getAttribute('data-unread-reply-count'));
    });
