(function(){var q=new URLSearchParams(location.search);
['transparent','chroma','debug'].forEach(function(k){if(q.has(k))document.body.classList.add(k);});
window.fit=function(){var st=document.querySelector('.stage');if(!st)return;st.style.transform='none';st.style.marginLeft='0';
var s=Math.min(innerWidth/1380,innerHeight/st.offsetHeight);st.style.transform='scale('+s+')';
st.style.marginLeft=Math.max(0,(innerWidth-1380*s)/2)+'px';};
addEventListener('resize',function(){fit();});})();
(function(){function p(n){return(n<10?'0':'')+n}
function tick(){document.querySelectorAll('.wt-cd[data-start]').forEach(function(el){var s=+el.dataset.start;if(!s)return;var d=s-Date.now();
if(d<=0){el.textContent='STARTING ANY MOMENT';return}
var t=Math.floor(d/1000),dd=Math.floor(t/86400),h=Math.floor(t%86400/3600),m=Math.floor(t%3600/60),sc=t%60;
el.textContent=(dd?dd+'D ':'')+p(h)+':'+p(m)+':'+p(sc);});
document.querySelectorAll('.wt-sub[data-ts]').forEach(function(el){if(el.textContent)return;var s=+el.dataset.ts;if(!s)return;
el.textContent=new Date(s).toLocaleString([],{weekday:'short',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'}).toUpperCase();});}
setInterval(tick,1000);tick();})();
/* Facecam: add ?cam to show your webcam inside the FACECAM box (?cam&mirror to flip it).
   Lives outside the live-refreshed markup, so the video never restarts when the score updates. */
(function(){var q=new URLSearchParams(location.search);if(!q.has('cam'))return;
document.body.classList.add('cam-live');
var box=document.createElement('div');box.id='camfx';var v=document.createElement('video');
v.autoplay=true;v.muted=true;v.playsInline=true;if(q.has('mirror'))v.style.transform='scaleX(-1)';
box.appendChild(v);document.body.appendChild(box);
if(navigator.mediaDevices&&navigator.mediaDevices.getUserMedia){
navigator.mediaDevices.getUserMedia({video:{width:{ideal:1280},height:{ideal:720}},audio:false})
.then(function(s){v.srcObject=s;}).catch(function(e){console.warn('facecam: '+e.message);document.body.classList.remove('cam-live');});}
function place(){var slot=document.querySelector('.cam');
if(!slot||!v.srcObject){box.style.display='none';}
else{var r=slot.getBoundingClientRect(),b=3*r.width/312;box.style.display='block';
box.style.left=(r.left+b)+'px';box.style.top=r.top+'px';box.style.width=(r.width-b)+'px';box.style.height=r.height+'px';}
requestAnimationFrame(place);}
place();})();
/* ===== YouTube "Subscribe" animation in the middle of the CRR / RRR line =====
   URL options:  ?nosub (turn off)   ?subevery=30 (seconds between plays, default 25)   ?subname=My%20Channel (optional label)
   Lives outside the live-refreshed markup (like the facecam), so the animation never restarts when the score updates. */
(function(){
var q=new URLSearchParams(location.search);if(q.has('nosub'))return;
var every=Math.max(10,+q.get('subevery')||25)*1000,name=q.get('subname')||'';
var box=document.createElement('div');box.id='subfx';
box.innerHTML='<div class="sf-wrap"><div class="sf-in"><div class="sf-yt"></div><div class="sf-name"></div>'+
'<div class="sf-bw"><div class="sf-btn"><span class="sf-l1">SUBSCRIBE</span><span class="sf-l2">SUBSCRIBED</span></div>'+
'<i class="sf-rip"></i>'+
'<svg class="sf-cur" viewBox="0 0 24 24"><path d="M4 2l15 9-6.5 1.6L16 20l-3 1.3-3.4-7.3L5 18z" fill="#fff" stroke="#000" stroke-width="1.4" stroke-linejoin="round"/></svg></div>'+
'<span class="sf-bell">\uD83D\uDD14</span></div></div>';
box.querySelector('.sf-name').textContent=name;
document.body.appendChild(box);
var wrap=box.firstChild,W=name?470:320; /* design width in stage pixels */
function place(){
  var slot=document.querySelector('.rates'),st=document.querySelector('.stage');
  if(!slot||!st){box.style.display='none';}
  else{
    var r=slot.getBoundingClientRect(),sr=st.getBoundingClientRect(),s=sr.width/1380,w=W*s,h=r.height-3*s; /* minus the row's bottom border */
    box.style.display='block';
    box.style.left=(r.left+(r.width-w)/2)+'px';box.style.top=r.top+'px';box.style.width=w+'px';box.style.height=h+'px';
    wrap.style.width=W+'px';wrap.style.height=(h/s)+'px';wrap.style.transform='scale('+s+')';
  }
  requestAnimationFrame(place);
}
place();
function play(){
  box.classList.remove('play');void box.offsetWidth;box.classList.add('play');
  setTimeout(function(){box.classList.remove('play');},7200);
}
setTimeout(play,3000);setInterval(play,every);
})();