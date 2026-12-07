const I18N_EXACT=new Map(I18N_DATA.map(([ru,en,es])=>[ru,{en,es}]));
const I18N_RULES=I18N_DATA.filter(([ru])=>/\{\w+\}/.test(ru)).map(([ru,en,es])=>{const names=(ru.match(/\{\w+\}/g)||[]).map(x=>x.slice(1,-1));const parts=ru.split(/\{\w+\}/).map(p=>p.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'));return {re:new RegExp('^'+parts.join('([\\s\\S]*?)')+'$'),names,tr:{en,es}}}).sort((a,b)=>b.re.source.length-a.re.source.length);
function i18nText(text,lang){
  if(!lang||lang==='ru')return text;
  const core=text.trim();
  if(!core)return text;
  const hit=I18N_EXACT.get(core);
  if(hit&&hit[lang])return text.replace(core,()=>hit[lang]);
  for(const r of I18N_RULES){
    const m=core.match(r.re);
    if(!m)continue;
    let out=r.tr[lang]||'';
    r.names.forEach((n,i)=>{out=out.split('{'+n+'}').join(m[i+1])});
    return text.replace(core,()=>out);
  }
  return text;
}
let CUR_LANG='ru';
const I18N_NODES=new WeakMap();
function i18nNode(node){
  const rec=I18N_NODES.get(node);
  const base=rec&&node.nodeValue===rec.applied?rec.orig:node.nodeValue;
  const out=i18nText(base,CUR_LANG);
  if(node.nodeValue!==out)node.nodeValue=out;
  I18N_NODES.set(node,{orig:base,applied:out});
}
const I18N_ATTRS=['title','placeholder','aria-label'];
const I18N_EL=new WeakMap();
function i18nEl(el){
  for(const a of I18N_ATTRS){
    if(!el.hasAttribute(a))continue;
    let rec=I18N_EL.get(el);
    if(!rec){rec={};I18N_EL.set(el,rec)}
    const cur=el.getAttribute(a);
    const r=rec[a];
    const base=r&&cur===r.applied?r.orig:cur;
    const out=i18nText(base,CUR_LANG);
    if(cur!==out)el.setAttribute(a,out);
    rec[a]={orig:base,applied:out};
  }
}
// Never translate what the user typed or what the model wrote, and keep big answers out of the walk.
const I18N_SKIP='.msg.user,.msg.assistant .body,.tool-out,.sk-pre,pre,code,textarea,script,style';
function translateDOM(root){
  if(!root)return;
  const walker=document.createTreeWalker(root,NodeFilter.SHOW_TEXT|NodeFilter.SHOW_ELEMENT,{acceptNode:n=>n.nodeType===1&&n.matches(I18N_SKIP)?NodeFilter.FILTER_REJECT:NodeFilter.FILTER_ACCEPT});
  let n;
  while((n=walker.nextNode())){
    if(n.nodeType===3){
      const p=n.parentNode;
      if(p&&(p.nodeName==='SCRIPT'||p.nodeName==='STYLE'))continue;
      if(n.nodeValue.trim())i18nNode(n);
    }else i18nEl(n);
  }
}
let i18nQueued=false;
function queueI18n(){if(i18nQueued)return;i18nQueued=true;requestAnimationFrame(()=>{i18nQueued=false;translateDOM(document.body)})}
function setLang(lang){
  if(!['ru','en','es'].includes(lang))lang='en';
  CUR_LANG=lang;
  try{localStorage.setItem('claudia-lang',lang)}catch{}
  document.documentElement.lang=lang;
  const sel=$('lang-select');if(sel)sel.value=lang;
  document.querySelectorAll('#lang-switch button').forEach(b=>b.classList.toggle('on',b.dataset.lang===lang));
  translateDOM(document.body);
}
