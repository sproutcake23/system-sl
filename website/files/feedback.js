/* feedback dialog — builds a Gmail compose draft to team-arise@googlegroups.com */
(function(){
 const EMAIL='team-arise@googlegroups.com';
 if(window.__slFeedbackInit)return;
 if(!document.querySelector('[data-feedback-open]'))return;
 window.__slFeedbackInit=true;
 const TYPES=['General','Bug','Idea','Question'];
 const dialog=document.createElement('dialog');
 dialog.className='fb-modal';
 dialog.id='fbModal';
 dialog.setAttribute('aria-labelledby','fbTitle');
 dialog.innerHTML=
  '<div class="fb-shell">'+
   '<div class="fb-head">'+
    '<div><span class="fb-tag">Feedback</span><h2 id="fbTitle">Tell us what you think.</h2></div>'+
    '<button class="fb-close" type="button" data-fb-close aria-label="Close feedback">×</button>'+
   '</div>'+
   '<div class="fb-form-wrap" id="fbFormWrap">'+
    '<p class="fb-lead">Found a bug, have an idea, or just have a question? Your message goes to <a href="https://mail.google.com/mail/?view=cm&amp;fs=1&amp;to='+encodeURIComponent(EMAIL)+'" target="_blank" rel="noopener">'+EMAIL+'</a>.</p>'+
    '<form class="fb-form" id="fbForm" novalidate>'+
     '<fieldset class="fb-types"><legend>What is this about?</legend><div class="fb-chips">'+
      TYPES.map(function(t,i){return '<label class="fb-chip"><input type="radio" name="fbType" value="'+t+'"'+(i===0?' checked':'')+'><span>'+t+'</span></label>'}).join('')+
     '</div></fieldset>'+
     '<div class="fb-row">'+
      '<label class="fb-field"><span>Name <em>optional</em></span><input name="fbName" type="text" autocomplete="name" maxlength="80" placeholder="Your name"></label>'+
      '<label class="fb-field"><span>Email <em>optional</em></span><input name="fbEmail" type="email" autocomplete="email" maxlength="120" placeholder="you@example.com"></label>'+
     '</div>'+
     '<label class="fb-field"><span>Message</span><textarea name="fbMessage" rows="5" maxlength="4000" placeholder="Describe the bug, idea, or question…" required aria-describedby="fbError"></textarea></label>'+
     '<p class="fb-error" id="fbError" role="alert" hidden></p>'+
     '<div class="fb-foot"><span class="fb-note">Opens Gmail compose in a new tab</span>'+
      '<span class="fb-actions"><button type="button" class="fb-btn ghost" data-fb-close>Cancel</button><button type="submit" class="fb-btn primary">Compose in Gmail ↗</button></span>'+
     '</div>'+
    '</form>'+
   '</div>'+
   '<div class="fb-done" id="fbDone" hidden>'+
    '<div class="fb-check" aria-hidden="true">✓</div>'+
    '<h3>Gmail is opening in a new tab.</h3>'+
    '<p>Press <b>Send</b> in the Gmail draft to deliver your feedback to <b>'+EMAIL+'</b>. If the new tab did not open, copy the draft below and email it to us.</p>'+
    '<div class="fb-recipient"><span>To</span><code>'+EMAIL+'</code><button type="button" class="fb-copy" data-fb-copy="address">Copy address</button></div>'+
    '<pre class="fb-draft" id="fbDraft" tabindex="0"></pre>'+
    '<div class="fb-actions"><button type="button" class="fb-btn ghost" data-fb-back>Back to edit</button><button type="button" class="fb-btn ghost" data-fb-copy="draft">Copy draft</button><a class="fb-btn primary" id="fbOpenMail" href="https://mail.google.com/mail/?view=cm&amp;fs=1&amp;to='+encodeURIComponent(EMAIL)+'" target="_blank" rel="noopener">Open Gmail again ↗</a></div>'+
   '</div>'+
   '<span class="fb-sr" id="fbCopyStatus" aria-live="polite"></span>'+
  '</div>';
 document.body.appendChild(dialog);
 const form=dialog.querySelector('#fbForm');
 const formWrap=dialog.querySelector('#fbFormWrap');
 const done=dialog.querySelector('#fbDone');
 const draftEl=dialog.querySelector('#fbDraft');
 const openMail=dialog.querySelector('#fbOpenMail');
 const errEl=dialog.querySelector('#fbError');
 const copyStatus=dialog.querySelector('#fbCopyStatus');
 const msgEl=form.querySelector('[name="fbMessage"]');
 const emailEl=form.querySelector('[name="fbEmail"]');
 let lastTrigger=null,composeHref='',draftText='';

 function focusable(){return Array.from(dialog.querySelectorAll('button,a[href],input,textarea')).filter(function(el){return !el.disabled&&el.offsetParent!==null})}
 function open(trigger){
  lastTrigger=trigger||null;
  if(typeof dialog.showModal==='function'){if(!dialog.open)dialog.showModal()}
  else{dialog.setAttribute('open','')}
  document.documentElement.classList.add('fb-open');
  var first=done.hidden?form.querySelector('input[name="fbType"]:checked'):dialog.querySelector('[data-fb-back]');
  if(first&&first.focus)setTimeout(function(){try{first.focus({preventScroll:true})}catch(e){first.focus()}},30);
 }
 function close(){
  if(typeof dialog.close==='function'&&dialog.open)dialog.close();else{dialog.removeAttribute('open');onClose()}
 }
 function onClose(){
  document.documentElement.classList.remove('fb-open');
  done.hidden=true;formWrap.hidden=false;
  if(lastTrigger&&lastTrigger.isConnected){try{lastTrigger.focus({preventScroll:true})}catch(e){lastTrigger.focus()}}
 }
 function showError(msg){
  errEl.textContent=msg;errEl.hidden=!msg;
  if(msg){msgEl.setAttribute('aria-invalid','true')}else{msgEl.removeAttribute('aria-invalid')}
 }
 function buildDraft(){
  var type=(form.querySelector('input[name="fbType"]:checked')||{}).value||'General';
  var name=(form.querySelector('[name="fbName"]').value||'').trim();
  var email=(form.querySelector('[name="fbEmail"]').value||'').trim();
  var msg=(msgEl.value||'').trim();
  var first=msg.split(/\r?\n/)[0].replace(/\s+/g,' ').slice(0,64);
  var subject='['+type+'] '+(first||'Feedback for The System');
  var from=name||email?(name)+(email?(name?' <':'')+email+(name?'>':''):''):'';
  var body='Type: '+type+'\n'+(from?'From: '+from+'\n':'')+'\n'+msg+'\n\n—\nSent from The System website';
  var url='https://mail.google.com/mail/?view=cm&fs=1&to='+encodeURIComponent(EMAIL)+'&su='+encodeURIComponent(subject)+'&body='+encodeURIComponent(body);
  var preview='To: '+EMAIL+'\nSubject: '+subject+'\n\n'+body;
  return {url:url,preview:preview};
 }
 function launch(url){
  var a=document.createElement('a');a.href=url;a.target='_blank';a.rel='noopener';a.style.display='none';a.setAttribute('aria-hidden','true');
  document.body.appendChild(a);
  try{a.click()}catch(e){try{window.open(url,'_blank','noopener')}catch(_){}}
  setTimeout(function(){a.remove()},0);
 }
 function copyText(text,label){
  function fallback(){
   var ta=document.createElement('textarea');ta.value=text;ta.setAttribute('readonly','');ta.style.position='fixed';ta.style.opacity='0';
   document.body.appendChild(ta);ta.select();var ok=false;try{ok=document.execCommand('copy')}catch(e){}ta.remove();return ok;
  }
  var doneFn=function(ok){
   copyStatus.textContent=ok?'Copied '+label:'Copy failed';
   if(label==='address'){
    var b=dialog.querySelector('[data-fb-copy="address"]');
    if(b){
     if(!b.dataset.label)b.dataset.label=b.textContent;
     clearTimeout(b._fbT);
     b.textContent=ok?'Copied ✓':'Copy failed';
     b._fbT=setTimeout(function(){b.textContent=b.dataset.label},1600);
    }
   }
  };
  if(navigator.clipboard&&navigator.clipboard.writeText){
   navigator.clipboard.writeText(text).then(function(){doneFn(true)},function(){doneFn(fallback())});
  }else{doneFn(fallback())}
 }
 document.addEventListener('click',function(e){
  var t=e.target.closest('[data-feedback-open]');
  if(!t)return;e.preventDefault();open(t);
 });
 dialog.addEventListener('click',function(e){
  if(e.target===dialog){close();return}
  if(e.target.closest('[data-fb-close]')){close();return}
  if(e.target.closest('[data-fb-back]')){done.hidden=true;formWrap.hidden=false;msgEl.focus();return}
  var cp=e.target.closest('[data-fb-copy]');
  if(cp){copyText(cp.dataset.fbCopy==='address'?EMAIL:draftText,cp.dataset.fbCopy==='address'?'address':'draft');return}
 });
 dialog.addEventListener('close',onClose);
 dialog.addEventListener('cancel',function(){document.documentElement.classList.remove('fb-open')});
 dialog.addEventListener('keydown',function(e){
  if(e.key==='Escape'){e.preventDefault();close();return}
  if(e.key==='Tab'){
   var f=focusable();if(!f.length)return;
   var first=f[0],last=f[f.length-1];
   if(e.shiftKey&&document.activeElement===first){e.preventDefault();last.focus()}
   else if(!e.shiftKey&&document.activeElement===last){e.preventDefault();first.focus()}
  }
 });
 form.addEventListener('input',function(e){
  if(e.target===msgEl||e.target===emailEl){showError('')}
 });
 form.addEventListener('submit',function(e){
  e.preventDefault();
  var msg=(msgEl.value||'').trim();
  var email=(emailEl.value||'').trim();
  if(!msg){showError('Write a message first.');msgEl.focus();return}
  if(email&&!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)){showError('Enter a valid email address, or leave it blank.');emailEl.setAttribute('aria-invalid','true');emailEl.focus();return}
  showError('');
  var d=buildDraft();composeHref=d.url;draftText=d.preview;
  draftEl.textContent=draftText;
  openMail.href=composeHref;
  formWrap.hidden=true;done.hidden=false;
  dialog.scrollTop=0;
  copyStatus.textContent='';
  var back=done.querySelector('[data-fb-back]');if(back&&back.focus)back.focus();
  launch(composeHref);
 });
 // keep dialog inside viewport on resize; native dialog handles it, no-op here
})();
