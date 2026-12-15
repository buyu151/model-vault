// "Fits on" filter: rows carry data-fit="GPU-SERVER:3 DESKTOP:2" (3 GPU, 2 GPU + RAM, 1 Colibri, 0 too big)
// and a .fit cell with one chip per server. Choose a server and how it may run; the choice is remembered.
(function(){
  const sel=document.getElementById('fitserver'), lvl=document.getElementById('fitlevel');
  if(!sel) return;
  const names={3:'GPU',2:'GPU + RAM',1:'Colibri',0:'too big'};
  try{const v=JSON.parse(localStorage.getItem('fitson')||'{}');if(v.s)sel.value=v.s;if(v.l)lvl.value=v.l}catch(e){}
  function apply(){
    const s=sel.value, l=+lvl.value; let shown=0, total=0;
    localStorage.setItem('fitson',JSON.stringify({s:s,l:lvl.value}));
    document.querySelectorAll('[data-fit]').forEach(r=>{
      const m={};(r.dataset.fit||'').split(' ').filter(Boolean).forEach(x=>{const i=x.lastIndexOf(':');m[x.slice(0,i)]=+x.slice(i+1)});
      const ok=!s||(s in m&&m[s]>=l);
      r.classList.toggle('fithide',!ok); total++; if(ok)shown++;
      r.querySelectorAll('.fit [data-s]').forEach(c=>{c.hidden=!!s&&c.dataset.s!==s});
    });
    // rows without data-fit (configs, mmproj, READMEs) stay visible: a quant often needs them
    const n=document.getElementById('fitcount'); if(n) n.textContent=s?`${shown} of ${total} fit on ${s.replace(/_/g,' ')} (${names[l]}${l<3?' or better':''})`:'';
  }
  sel.addEventListener('change',apply); lvl.addEventListener('change',apply); apply();
})();
