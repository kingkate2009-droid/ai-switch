/* Parse CommonMark locally; construct only allowed DOM nodes and attributes. */
const chatMarkdown = window.markdownit({html:true, linkify:false});
const originalFence = chatMarkdown.renderer.rules.fence;
chatMarkdown.renderer.rules.fence = (tokens, i, ...args) => tokens[i].info.trim().toLowerCase() === 'html' ? tokens[i].content : originalFence(tokens,i,...args);
const chatTags = new Set('p h1 h2 h3 h4 h5 h6 ul ol li blockquote em strong s table thead tbody tr th td a'.split(' '));
function chatFormat(target, source) {
  const inert = document.createElement('template'); inert.innerHTML = chatMarkdown.render(source);
  function append(parent, n, depth) {
    if (n.nodeType===3) { parent.append(document.createTextNode(n.data)); return; }
    if (n.nodeType!==1 || depth>64 || n.namespaceURI!=='http://www.w3.org/1999/xhtml') return;
    const tag=n.localName;
    if (['script','style','iframe','object','embed','template','form','head','title'].includes(tag)) return;
    let container=parent;
    if (chatTags.has(tag) || ['br','hr','pre','code','div','span','b','i','u','caption','figure','figcaption','details','summary','img'].includes(tag)) {
      const node=document.createElement(tag);
      if(tag==='img') {
        const url=n.getAttribute('src') || '';
        if(!/^(?:https?:\/\/|data:image\/(?:png|jpeg|gif|webp);base64,|\/api\/chat\/media\/content\/)/i.test(url)) return;
        node.alt=n.getAttribute('alt') || ''; node.referrerPolicy='no-referrer'; node.loading='lazy'; node.className='chat-asset'; node.src=url;
      }
      if(tag==='a') {
        const href=n.getAttribute('href') || '';
        if(/^(https?:\/\/|mailto:)/i.test(href)) node.href=href;
        node.target='_blank'; node.rel='noopener noreferrer';
      }
      if(tag==='ol' && n.hasAttribute('start')) node.start=Number(n.getAttribute('start'));
      parent.append(node); container=node;
    }
    for (const child of n.childNodes) append(container, child, depth+1);
  }
  for(const n of inert.content.childNodes) append(target,n,0);
  chatArtifact(target, source);
}

function chatArtifacts(source) {
  const blocks=chatMarkdown.parse(source, {}).filter(t=>t.type==='fence');
  const artifacts=blocks.filter(t=>/^(?:html|svg|xml)\b/i.test(t.info.trim()) || /^\s*(?:<!doctype html|<html\b|<svg\b)/i.test(t.content))
    .map(t=>({raw:t.content, svg:/^\s*(?:<\?xml[^>]*>\s*)?<svg\b/i.test(t.content)}));
  if(!artifacts.length && /^\s*(?:<!doctype html|<html\b|<svg\b|<\?xml\b)/i.test(source)) artifacts.push({raw:source,svg:/^\s*(?:<\?xml[^>]*>\s*)?<svg\b/i.test(source)});
  return artifacts.filter(a=>a.raw && a.raw.length<=1000000);
}

function chatDownloadFile(raw, filename, type='text/html;charset=utf-8') {
  const url=URL.createObjectURL(new Blob([raw],{type}));
  const a=document.createElement('a'); a.href=url; a.download=filename; document.body.append(a); a.click(); a.remove();
  setTimeout(()=>URL.revokeObjectURL(url),30000);
}

function chatReplyHTML(source) {
  const artifact=chatArtifacts(source).find(a=>!a.svg);
  if(artifact) return artifact.raw;
  const content=document.createElement('div'); chatFormat(content,source);
  content.querySelectorAll('[data-chat-artifact]').forEach(n=>n.remove());
  return '<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>AI Switch</title></head><body>'+content.innerHTML+'</body></html>';
}

function chatArtifact(target, source) {
  for(const [index,{raw,svg}] of chatArtifacts(source).entries()) {
  const details=document.createElement('details'), summary=document.createElement('summary');
  details.dataset.chatArtifact='';
  summary.textContent=_('chat.artifact')+' '+(index+1); details.append(summary);
  const note=document.createElement('p'); note.textContent=_('chat.artifactNote'); details.append(note);
  const preview=document.createElement('button'); preview.type='button'; preview.textContent=_('chat.artifactPreview');
  preview.className='btn btn-sm';
  preview.onclick=()=>{
    details.querySelector('iframe')?.remove();
    // Inline scripts run only in an opaque origin; no same-origin, popup or navigation permissions.
    const frame=document.createElement('iframe'); frame.title=_('chat.artifact'); frame.setAttribute('sandbox','allow-scripts'); frame.referrerPolicy='no-referrer';
    frame.style.cssText='width:100%;height:460px;border:1px solid #888';
    const csp="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src 'none'; connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'";
    const safe=new DOMParser().parseFromString(raw,'text/html');
    safe.querySelectorAll('meta,base,iframe,object,embed,link,script[src]').forEach(n=>n.remove());
    safe.querySelectorAll('*').forEach(n=>{
      for(const attr of [...n.attributes]) {
        if(['srcdoc','action','formaction'].includes(attr.name)
          || (['href','xlink:href','src'].includes(attr.name) && !/^(?:#|data:image\/(?:png|jpeg|gif|webp);base64,)/i.test(attr.value))) n.removeAttribute(attr.name);
      }
    });
    const policy=safe.createElement('meta'); policy.httpEquiv='Content-Security-Policy'; policy.content=csp; safe.head.prepend(policy);
    frame.srcdoc='<!doctype html>'+safe.documentElement.outerHTML;
    details.insertBefore(frame, code);
    frame.scrollIntoView({block:'nearest'});
  };
  const download=document.createElement('button'); download.type='button'; download.textContent=_('chat.artifactDownload');
  download.className='btn btn-sm';
  download.onclick=()=>chatDownloadFile(raw,'artifact-'+(index+1)+(svg?'.svg':'.html'),svg?'image/svg+xml;charset=utf-8':'text/html;charset=utf-8');
  const code=document.createElement('pre'); code.textContent=raw;
  details.append(preview,download,code); target.append(details);
  }
}

function chatToolEvent(answer, data) {
  const tools = answer.tools ||= [];
  let entry = tools.find(t => t.index === data.index && t.kind === data.kind);
  if (!entry) { entry = {kind:data.kind,index:data.index,name:'',call_id:'',value:''}; tools.push(entry); }
  if (data.name) entry.name = data.name;
  if (data.call_id) entry.call_id = data.call_id;
  entry.value = data.replace ? data.value : entry.value + data.value;
  entry.failed = !!data.failed;
}
