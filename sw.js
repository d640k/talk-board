// Talk Board offline helper: keeps a copy of the app on the phone so it opens without a signal.
// Boards, pictures and recordings already live on the phone (IndexedDB); this only covers the app itself.
// Edits to index.html don't need a version bump: the page is fetched fresh whenever the phone is online.
// Bump VERSION only when the lists below change.
const VERSION='tb-v1',SYMBOLS='tb-symbols';
const SHELL=['./','manifest.webmanifest','icon.svg','icon-192.png','icon-512.png','apple-touch-icon.png'];
const LIBS=['https://cdnjs.cloudflare.com/ajax/libs/Sortable/1.15.2/Sortable.min.js',
  'https://cdn.jsdelivr.net/npm/cropperjs@1.6.2/dist/cropper.min.css',
  'https://cdn.jsdelivr.net/npm/cropperjs@1.6.2/dist/cropper.min.js'];
// These addresses never change what they serve, so a saved copy is always good.
const LIB_HOSTS=['cdnjs.cloudflare.com','cdn.jsdelivr.net'],SYMBOL_HOST='static.arasaac.org',MAX_SYMBOLS=300;
const scopeURL=()=>self.registration.scope;

self.addEventListener('install',e=>e.waitUntil((async()=>{
  const c=await caches.open(VERSION);
  await c.addAll(SHELL);
  // Libraries are nice to have offline, but a CDN hiccup shouldn't stop the app installing.
  await Promise.all(LIBS.map(u=>getLib(u).then(r=>r&&c.put(u,r)).catch(()=>{})));
  await self.skipWaiting();
})()));

self.addEventListener('activate',e=>e.waitUntil((async()=>{
  for(const k of await caches.keys())if(k!==VERSION&&k!==SYMBOLS)await caches.delete(k);
  await self.clients.claim();
})()));

self.addEventListener('fetch',e=>{
  const r=e.request;if(r.method!=='GET')return;
  const u=new URL(r.url);
  if(u.origin===location.origin){
    if(r.mode==='navigate'){
      // Only the app's own page; the ?add= share links are the same page.
      if(u.pathname===new URL(scopeURL()).pathname||u.pathname.endsWith('/index.html'))e.respondWith(fresh(r,scopeURL()));
    }else e.respondWith(fresh(r,u.origin+u.pathname));
  }
  else if(LIB_HOSTS.includes(u.hostname))e.respondWith(saved(r,VERSION));
  else if(u.hostname===SYMBOL_HOST)e.respondWith(saved(r,SYMBOLS));
  // Everything else (Google sign-in, Drive, symbol search) goes straight to the network.
});

// Newest copy when online; the saved one when offline or if the network takes more than 3 s.
async function fresh(req,key){
  const c=await caches.open(VERSION);
  const net=fetch(req).then(res=>{if(res.ok)c.put(key,res.clone());return res;});
  net.catch(()=>{});
  try{const res=await Promise.race([net,new Promise(r=>setTimeout(r,3000))]);if(res)return res;}catch(e){}
  return (await c.match(key))||net;
}

// Saved copy first, else fetch and save it. CORS mode keeps entries small (opaque ones are padded in the quota).
async function saved(req,name){
  const c=await caches.open(name);
  const hit=await c.match(req.url);if(hit)return hit;
  if(name===VERSION){const res=await getLib(req.url);if(res){await c.put(req.url,res.clone());return res;}return fetch(req);}
  let res;
  try{res=await fetch(req.url,{mode:'cors',credentials:'omit'});}catch(e){return fetch(req);}
  if(res.ok){await c.put(req.url,res.clone());trim(c);}
  return res;
}
// A library file, in CORS mode if the CDN allows it, else as an opaque copy (it still runs; it just counts as larger).
async function getLib(u){
  try{const r=await fetch(u,{mode:'cors',credentials:'omit'});if(r.ok)return r;}catch(e){}
  try{const r=await fetch(u,{mode:'no-cors'});if(r.ok||r.type==='opaque')return r;}catch(e){}
  return null;
}
async function trim(c){const keys=await c.keys();for(const k of keys.slice(0,Math.max(0,keys.length-MAX_SYMBOLS)))await c.delete(k);}
