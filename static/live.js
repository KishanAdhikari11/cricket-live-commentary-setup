const app=document.getElementById('app'),conn=document.getElementById('conn');
function setTitle(){const m=document.getElementById('meta');if(m&&m.dataset.title)document.title=m.dataset.title;if(window.fit)fit();}
async function tick(){
  try{
    const r=await fetch('__FRAG__',{cache:'no-store'});
    if(!r.ok)throw new Error(r.status);
    const html=await r.text();
    if(html!==window.__last){
      const c=document.querySelector('.comm'),st=c?c.scrollTop:0;
      app.innerHTML=html;window.__last=html;
      const c2=document.querySelector('.comm');if(c2)c2.scrollTop=st;
      setTitle();flashBallEvent();
    }
    conn.className='';conn.textContent='● live';
  }catch(e){conn.className='bad';conn.textContent='○ reconnecting…';}
}
function flashBallEvent(){
  const el=document.querySelector('.lbl');
  const box=document.querySelector('.ballbox');
  if(!el||!box)return;
  const id=el.dataset.ballId||'';
  // text to rest on once the event has flashed: BALL normally, OVER when the over has just finished
  const idle=el.dataset.idle||'BALL';
  const cls=(t)=>'lbl'+(t.length>10?' lbl-xs':t.length>7?' lbl-s':'')+' l-'+t.replace(/\s+/g,'');
  const settle=(node)=>{node.textContent=idle;node.className=cls(idle);};
  // After the 2s flash, keep label as idle even if the server still sends the event text
  if(window.__settledBallId===id){
    if(el.textContent.trim()!==idle){
      settle(el);
    }
    box.classList.remove('fx-four','fx-six','fx-wicket');
    return;
  }
  if(window.__ballId===id)return; // already animating this ball
  window.__ballId=id;
  clearTimeout(window.__ballTimer);
  clearTimeout(window.__fxTimer);
  box.classList.remove('fx-four','fx-six','fx-wicket');
  const kind=el.dataset.eventKind||'';
  if(kind){
    box.classList.add('fx-'+kind);
    window.__fxTimer=setTimeout(()=>{
      const current=document.querySelector('.ballbox');
      if(current)current.classList.remove('fx-four','fx-six','fx-wicket');
    },1750);
  }
  if(el.textContent.trim()!==idle){
    window.__ballTimer=setTimeout(()=>{
      const current=document.querySelector('.lbl');
      if(current&&current.dataset.ballId===id){
        const now=current.dataset.idle||'BALL';
        current.textContent=now;
        current.className=cls(now);
        window.__settledBallId=id;
      }
    },2000);
  }else{
    window.__settledBallId=id;
  }
}
setTitle();window.__last=app.innerHTML;conn.textContent='● live';flashBallEvent();
setInterval(tick,__INTERVAL__);