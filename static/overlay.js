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