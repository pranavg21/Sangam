(() => {
  'use strict';
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
  const navigation = $('#rail'), opener = $('[data-open-nav]');
  function closeNav() {
    if (!document.body.classList.contains('nav-on')) return;
    document.body.classList.remove('nav-on');
    opener.setAttribute('aria-expanded', 'false');
    $('.main-col').removeAttribute('inert');
    opener.focus();
  }
  opener?.addEventListener('click', () => {
    document.body.classList.add('nav-on');
    $('.main-col').setAttribute('inert','');
    opener.setAttribute('aria-expanded','true');
    $('a',navigation).focus();
  });
  $$('[data-close-nav]').forEach(b => b.addEventListener('click', closeNav));
  window.addEventListener('resize', () => { if (innerWidth > 1040) closeNav(); });
  const popovers = $$('details.popover');
  function dismiss(except) {
    popovers.forEach(p => { if (p !== except && p.open) p.open = false; });
  }
  popovers.forEach(p => p.addEventListener('toggle', () => {
    if (!p.open) return;
    dismiss(p);
    const content = $('.pop',p);
    content.classList.remove('edge-left','edge-right');
    const box = content.getBoundingClientRect();
    if (box.left < 6) content.classList.add('edge-left');
    if (box.right > innerWidth-6) content.classList.add('edge-right');
    const next = content.getBoundingClientRect();
    if (next.left < 4 || next.right > innerWidth-4) content.classList.add('mobile-center');
  }));
  document.addEventListener('click', event => {
    const source = event.target;
    dismiss(source.closest('.popover'));
    if (source.closest('[data-dismiss]')) source.closest('.notice').remove();
    if (source.closest('[data-back]')) {
      if (document.referrer && new URL(document.referrer).origin === location.origin && history.length>1) history.back();
      else location.assign('/');
    }
    const row = source.closest('[data-row]');
    if (row && !source.closest('a, button, details, input, summary') && !window.getSelection().toString()) {
      const link = $('.row-link',row);
      if (link) {
        if (event.ctrlKey || event.metaKey) window.open(link.href,'_blank','noopener');
        else location.assign(link.href);
      }
    }
  });
  document.addEventListener('focusin', e => dismiss(e.target.closest('.popover')));
  const search = $('#global-search');
  const shortcut = $('[data-shortcut]');
  if (shortcut && !/mac|iphone|ipad/i.test(navigator.platform)) shortcut.textContent = 'Ctrl K';
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') {
      const open = $('.popover[open]');
      if (open) { dismiss(); $('summary',open).focus(); }
      else closeNav();
    }
    if (search && (e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      if (search.offsetWidth) {search.focus(); search.select();}
      else location.assign('/search/');
    }
  });
  for (const graph of $$('[data-chart]')) {
    const points = $$('[data-point]',graph);
    const tip = $('.plot-tip',graph.parentElement);
    let index = -1;
    function reset(){
      if (index>=0 && points.length>1) points[index].setAttribute('visibility','hidden');
      index = -1;
      tip.hidden = true;
    }
    function show(i) {
      if (index === i) return;
      reset();
      index = i;
      const mark = points[i];
      mark.setAttribute('visibility','visible');
      const { label, a, b } = mark.dataset;
      tip.firstElementChild.textContent = label;
      tip.children[1].textContent = 'Net advised  '+a;
      tip.children[2].textContent = 'Bank receipts  '+b;
      tip.classList.toggle('right', i<points.length/2);
      tip.hidden = false;
    }
    graph.addEventListener('pointermove', e => {
      const r = graph.getBoundingClientRect();
      show(Math.max(0,Math.min(points.length-1,Math.round((e.clientX-r.left)/r.width*(points.length-1)))));
    });
    graph.addEventListener('pointerleave',reset);
    graph.addEventListener('blur',reset);
    graph.addEventListener('focus',()=>show(index<0 ? 0 : index));
    graph.addEventListener('keydown',e=>{
      if (e.key === 'Escape') reset();
      else if (e.key==='ArrowRight' || e.key==='ArrowLeft'){
        e.preventDefault();
        show(Math.max(0,Math.min(points.length-1,index+(e.key==='ArrowRight'?1:-1))));
      }
    });
  }
  for (const form of $$('form[method="post" i]:not([data-download])')) {
    form.addEventListener('submit',event=>{
      if (form.dataset.sending) {event.preventDefault(); return;}
      form.dataset.sending='1';
      event.submitter?.setAttribute('aria-busy','true');
    });
  }
  window.addEventListener('pageshow',event=>{
    if (event.persisted && document.body.dataset.lock) location.reload();
    for (const node of $$('[aria-busy]')) node.removeAttribute('aria-busy');
    for (const form of $$('form[data-sending]')) delete form.dataset.sending;
  });
  if (document.body.dataset.lock) {
    const end = Date.now() + Number(document.body.dataset.lock)*1000;
    const lock = () => {
      if (Date.now() >= end) {
        document.body.replaceChildren();
        location.replace('/accounts/login/');
      }
    };
    setInterval(lock, 2000);
    document.addEventListener('visibilitychange',lock);
  }
})();

(() => {
 const rows = document.querySelector('[data-rows]');
 if (!rows) return;
 const form=rows.closest('form');
 const add=form.querySelector('[data-add-row]');
 const remove=form.querySelector('[data-remove-row]');
 function recount(previous) {
   const n = rows.children.length;
   if (Number(form.elements.count.value)===previous) form.elements.count.value=n;
   form.elements.namedItem('size').value=n;
   add.hidden=n>=10;
   remove.hidden=n<=1;
   form.querySelector('[data-counter]').textContent=n+' of 10';
 }
 add.addEventListener('click', e=>{
   e.preventDefault();
   const n=rows.children.length;
   if (n>=10) return;
   const node=rows.firstElementChild.cloneNode(true);
   node.querySelector('[data-index]').textContent=n+1;
   for(const f of node.querySelectorAll('input,select')){
     f.name=f.name.replace(/^r0_/,'r'+n+'_');
     if(f.tagName==='SELECT') { f.selectedIndex = 0; if(f.name.endsWith('_basis')) f.value='unknown'; }
     else if(f.type!=='date') f.value= /_(tax|adjustment)$/.test(f.name)?'0':'';
   }
   rows.append(node); recount(n); node.querySelector('input').focus();
 });
 remove.addEventListener('click',e=>{
   e.preventDefault();
   const n=rows.children.length;
   if (n<=1) return;
   if([...rows.lastElementChild.querySelectorAll('input')].some(f=>f.value && f.type!=='date' && f.value!=='0') && !window.confirm('Remove the last unposted row?'))return;
   rows.lastElementChild.remove();recount(n);
 });
})();
