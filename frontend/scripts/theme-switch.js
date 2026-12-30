(function(){
    var f=document.querySelector('.theme-switcher');
    if(!f)return;
    var r=document.documentElement;
    var btns=[].slice.call(f.querySelectorAll('button[name="theme"]'));
    var last='',timer=0;
    btns.forEach(function(b){b.addEventListener('click',function(){last=b.value;});});
    function updateMeta(t){
        var cs=document.querySelector('meta[name="color-scheme"]');
        if(cs)cs.setAttribute('content',t==='system'?'light dark':t);
        var hd=document.head;
        if(!hd)return;
        var metas=[].slice.call(document.querySelectorAll('meta[name="theme-color"]'));
        if(t==='system'){
            metas.forEach(function(m){if(m.parentNode)m.parentNode.removeChild(m);});
            var ml=document.createElement('meta');
            ml.setAttribute('name','theme-color');
            ml.setAttribute('content','#f1ede3');
            ml.setAttribute('media','(prefers-color-scheme: light)');
            hd.appendChild(ml);
            var md=document.createElement('meta');
            md.setAttribute('name','theme-color');
            md.setAttribute('content','#1a1917');
            md.setAttribute('media','(prefers-color-scheme: dark)');
            hd.appendChild(md);
        }else{
            var col=t==='dark'?'#1a1917':'#f1ede3';
            var tc=null;
            metas.forEach(function(m){
                if(!tc&&!m.getAttribute('media')){tc=m;}else if(m.parentNode){m.parentNode.removeChild(m);}
            });
            if(!tc){
                tc=document.createElement('meta');
                tc.setAttribute('name','theme-color');
                hd.appendChild(tc);
            }
            tc.setAttribute('content',col);
        }
    }

    function apply(t){
        if(t!=='light'&&t!=='dark'&&t!=='system')t='system';
        var swap=function(){
            r.classList.add('theme-switching');
            r.setAttribute('data-theme',t);
            btns.forEach(function(b){b.setAttribute('aria-pressed',b.value===t?'true':'false');});
            updateMeta(t);
            clearTimeout(timer);
            timer=setTimeout(function(){r.classList.remove('theme-switching');},260);
        };
        var reduced=window.matchMedia&&window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        if(document.startViewTransition&&!reduced){try{document.startViewTransition(swap);}catch(e){swap();}}else{swap();}
    }
    f.addEventListener('submit',function(e){
        var t=(e.submitter&&e.submitter.value)||last;
        if(!t)return;
        e.preventDefault();
        if(r.getAttribute('data-theme')===t)return;
        apply(t);
        var body=new URLSearchParams();
        body.set('theme',t);
        var nx=f.querySelector('input[name="next"]');
        if(nx&&nx.value)body.set('next',nx.value);
        if(window.fetch){
            fetch(f.action,{
                method:'POST',
                credentials:'same-origin',
                headers:{'Content-Type':'application/x-www-form-urlencoded','X-Requested-With':'fetch'},
                body:body.toString()
            }).catch(function(){});
        }
    });
})();
