(function(){
"use strict";
var h=location.hostname,seg=location.pathname.split("/")[1];
var REPO=(/\.github\.io$/.test(h)&&seg)?h.split(".")[0]+"/"+seg:"rohro1/Bachelor";
var API="https://api.github.com/repos/"+REPO;
var tabs=[["sync","Sync"],["series","Series & filters"],["settings","Quality & channel"],["logs","Logs"],["connect","Connect"]];
var gen=0;

function ls(k,v){try{if(v===undefined)return localStorage.getItem(k);if(v===null)localStorage.removeItem(k);else localStorage.setItem(k,v)}catch(e){}return null}
function esc(s){return String(s==null?"":s).replace(/[&<>"]/g,function(c){return{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]})}
function $(s){return document.querySelector(s)}
function when(x){return x?new Date(x).toLocaleString():""}
function dur(a,b){var s=Math.max(0,Math.round((new Date(b)-new Date(a))/1000)),m=Math.floor(s/60);return m>=60?Math.floor(m/60)+"h "+(m%60)+"m":m+"m "+(s%60)+"s"}
function dec(b){var bin=atob(b.replace(/\s/g,"")),a=new Uint8Array(bin.length),i;for(i=0;i<bin.length;i++)a[i]=bin.charCodeAt(i);return new TextDecoder().decode(a)}
function enc(s){var a=new TextEncoder().encode(s),bin="",i;for(i=0;i<a.length;i++)bin+=String.fromCharCode(a[i]);return btoa(bin)}
function nt(s){return String(s||"").toLowerCase().replace(/[\s_|·•:;,\-–—]+/g," ").trim()}
function trimLines(t){return t.split("\n").map(function(l){return l.replace(/\s+$/,"")}).filter(function(l){return l.trim()}).join("\n")}

async function gh(path,o){
  o=o||{};
  var hd={"Accept":"application/vnd.github+json"},t=ls("ghtoken");
  if(t)hd.Authorization="Bearer "+t;
  if(o.body)hd["Content-Type"]="application/json";
  var r=await fetch(path.indexOf("http")===0?path:API+path,{method:o.method||"GET",headers:hd,body:o.body?JSON.stringify(o.body):undefined});
  if(o.raw)return r;
  if(r.status===204)return{};
  var d=null;try{d=await r.json()}catch(e){}
  if(!r.ok){
    var m=(d&&d.message)||("HTTP "+r.status);
    if(t&&(r.status===401||r.status===403||r.status===404))m+=" (check the token's permissions on the Connect tab)";
    throw new Error(m);
  }
  return d;
}
async function dispatch(doc,retry){
  await gh("/actions/workflows/sync.yml/dispatches",{method:"POST",body:{ref:"main",inputs:{doctor:String(!!doc),retry_failed:String(!!retry)}}});
}
async function setVar(n,v){
  try{await gh("/actions/variables/"+n,{method:"PATCH",body:{name:n,value:v}})}
  catch(e){if(/not found/i.test(e.message))await gh("/actions/variables",{method:"POST",body:{name:n,value:v}});else throw e}
}
async function getVar(n){try{return (await gh("/actions/variables/"+n)).value||""}catch(e){return ""}}
function badge(r){
  var s=r.status==="completed"?r.conclusion:r.status;
  var c=s==="success"?"ok":(s==="failure"||s==="cancelled"?"err":"run");
  return '<span class="adm-bd '+c+'">'+esc(s)+'</span>';
}
function say(t,c){var m=$("#adm-msg");if(m)m.innerHTML='<div class="adm-n '+(c||"")+'">'+esc(t)+'</div>'}
function needTok(){
  if(ls("ghtoken"))return false;
  $("#adm-c").innerHTML='<p>Connect your GitHub token first.</p><button class="adm-b big" id="go">Open Connect tab</button>';
  $("#go").onclick=function(){show("connect")};
  return true;
}

/* ---------------- shell ---------------- */
var css=document.createElement("style");
css.textContent=
"#adm-ov{position:fixed;left:0;top:0;right:0;bottom:0;background:#0b0f1a;z-index:30;overflow:auto;display:none}"+
".adm-w{max-width:70rem;margin:0 auto;padding:1.2rem 2rem 4rem}"+
".adm-h{display:flex;align-items:center;flex-wrap:wrap;margin-bottom:1rem}"+
".adm-h>b{font-size:1.6rem;margin-right:1.5rem}"+
"#adm-tabs{flex:1}"+
".adm-b{display:inline-block;background:#18213a;border:0;border-radius:2rem;padding:.55rem 1.2rem;margin:.2rem .5rem .2rem 0;cursor:pointer;color:#eef2ff;font:inherit}"+
".adm-b:hover{background:#26335a}.adm-b.on{background:#2f6f5a}.adm-b.big{background:#2f6f5a;padding:.8rem 1.6rem}"+
".adm-n{background:#18213a;border-radius:.7rem;padding:.7rem 1rem;margin:.5rem 0}.adm-n.ok{background:#1d4d3a}.adm-n.err{background:#5a2330}"+
".adm-card{background:#121a2e;border-radius:.9rem;padding:1rem 1.2rem;margin:.7rem 0}"+
".adm-row{margin:.8rem 0}"+
".adm-bd{display:inline-block;border-radius:.5rem;padding:.1rem .6rem;font-size:.85rem;font-weight:700;background:#444}.adm-bd.ok{background:#2f9e6a}.adm-bd.err{background:#c0394f}.adm-bd.run{background:#d49a1a;color:#111}"+
".adm-t,.adm-s{width:100%;background:#121a2e;color:#eef2ff;border:2px solid #2a3556;border-radius:.6rem;padding:.6rem .8rem;font:inherit}"+
"textarea.adm-t{font-family:Consolas,monospace;font-size:.9rem;min-height:9rem}"+
".adm-pre{background:#05070d;border-radius:.7rem;padding:.8rem;max-height:60vh;overflow:auto;font:12px/1.45 Consolas,monospace;white-space:pre-wrap;word-break:break-all}"+
".adm-run{display:flex;align-items:center;width:100%;text-align:left;background:#121a2e;border:0;border-radius:.7rem;padding:.7rem 1rem;margin:.35rem 0;color:#eef2ff;font:inherit;cursor:pointer}"+
".adm-run:hover{background:#1b2542}.adm-run>*{margin-right:1rem}.adm-run small{color:#8fa0c8}"+
".adm-w label{display:block;margin:1rem 0 .3rem;font-weight:600}.adm-w small.hint{color:#8fa0c8;display:block;margin:.2rem 0}"+
".adm-w ol{line-height:1.6}.adm-w code{background:#18213a;padding:.05rem .4rem;border-radius:.3rem}";
document.head.appendChild(css);

var ov=document.createElement("div");ov.id="adm-ov";
ov.innerHTML='<div class="adm-w"><div class="adm-h"><b>Admin</b><div id="adm-tabs"></div><button class="adm-b" id="adm-x">Close</button></div><div id="adm-body"></div></div>';
document.body.appendChild(ov);
ov.addEventListener("keydown",function(e){e.stopPropagation();if(e.keyCode===27)close()});
$("#adm-x").onclick=function(){close()};
$("#adm-tabs").addEventListener("click",function(e){var t=e.target.getAttribute&&e.target.getAttribute("data-t");if(t)show(t)});

function open(){ov.style.display="block";document.body.style.overflow="hidden";show(ls("admtab")||(ls("ghtoken")?"sync":"connect"))}
function close(){gen++;ov.style.display="none";document.body.style.overflow=""}

var btn=document.createElement("button");
btn.className="chip";btn.id="admbtn";btn.textContent="Admin";btn.style.marginLeft="1rem";
btn.onclick=open;
var top=document.getElementById("top");
if(top)top.insertBefore(btn,document.getElementById("meta"));

function show(t){
  gen++;var g=gen;ls("admtab",t);
  $("#adm-tabs").innerHTML=tabs.map(function(x){return '<button class="adm-b'+(x[0]===t?" on":"")+'" data-t="'+x[0]+'">'+x[1]+'</button>'}).join("");
  $("#adm-body").innerHTML='<div id="adm-msg"></div><div id="adm-c">Loading...</div>';
  var f={sync:tSync,series:tSeries,settings:tSettings,logs:tLogs,connect:tConnect}[t];
  f(g).catch(function(e){say(e.message||String(e),"err")});
}

/* ---------------- Connect ---------------- */
async function tConnect(){
  $("#adm-c").innerHTML=
  '<div class="adm-card"><b>One-time setup (about 2 minutes)</b><ol>'+
  '<li>On GitHub: profile photo, <b>Settings</b>, <b>Developer settings</b>, <b>Personal access tokens</b>, <b>Fine-grained tokens</b>, <b>Generate new token</b>.</li>'+
  '<li><b>Repository access:</b> Only select repositories, then choose <code>'+esc(REPO.split("/")[1])+'</code>.</li>'+
  '<li><b>Repository permissions:</b> Actions = Read and write, Contents = Read and write, Variables = Read and write.</li>'+
  '<li>Set an expiration (1 year is fine), generate, copy the token and paste it below.</li></ol>'+
  '<small class="hint">The token is stored only in this browser and is sent only to api.github.com. Do not enter it on shared computers or on the TV. Use Remove token when you are done on any device that is not yours.</small></div>'+
  '<label>GitHub token</label><input class="adm-t" id="tk" type="password" placeholder="github_pat_..." autocomplete="off">'+
  '<div class="adm-row"><button class="adm-b big" id="tks">Save and test</button><button class="adm-b" id="tkr">Remove token</button></div>';
  $("#tk").value=ls("ghtoken")?"\u2022\u2022\u2022\u2022\u2022\u2022\u2022\u2022 (saved)":"";
  $("#tks").onclick=async function(){
    var v=$("#tk").value.trim();
    if(!v||v.indexOf("\u2022")>-1){say("Paste a token first.","err");return}
    ls("ghtoken",v);
    try{await gh("/actions/workflows/sync.yml");await gh("/contents/series.txt?ref=main");say("Connected. You can use the other tabs now.","ok")}
    catch(e){ls("ghtoken",null);say("Token rejected: "+e.message,"err")}
  };
  $("#tkr").onclick=function(){ls("ghtoken",null);$("#tk").value="";say("Token removed from this browser.","ok")};
}

/* ---------------- Sync ---------------- */
async function tSync(g){
  if(needTok())return;
  $("#adm-c").innerHTML=
  '<div class="adm-card" id="st">Checking the latest sync...</div>'+
  '<div class="adm-row"><button class="adm-b big" id="r1">Run sync now</button><button class="adm-b" id="r2">Run diagnostics only</button><button class="adm-b" id="r3">Retry failed videos</button></div>'+
  '<small class="hint">If a sync is already running, a new one waits in line and starts when it finishes.</small><div id="lib"></div>';
  function go(doc,retry,label){return async function(){
    try{await dispatch(doc,retry);say(label+" started. Opening Logs...","ok");setTimeout(function(){show("logs")},2500)}
    catch(e){say(e.message,"err")}}}
  $("#r1").onclick=go(false,false,"Sync");
  $("#r2").onclick=go(true,false,"Diagnostics");
  $("#r3").onclick=go(false,true,"Retry");
  var d=await gh("/actions/workflows/sync.yml/runs?per_page=1");
  if(g!==gen)return;
  var r=d.workflow_runs&&d.workflow_runs[0];
  $("#st").innerHTML=r?('Latest sync: '+badge(r)+' started '+esc(when(r.run_started_at||r.created_at))+(r.status==="completed"?' &middot; took '+esc(dur(r.run_started_at,r.updated_at)):' &middot; running now')):'No sync has run yet.';
  var L=await (await fetch("library.json?t="+Date.now())).json();
  if(g!==gen)return;
  var cnt={},names={},fl=L.failed||{},html='<div class="adm-card"><b>Library</b><br>'+L.videos.length+' videos &middot; checked '+esc(when(L.checked))+'<br>';
  (L.series||[]).forEach(function(s){names[s.id]=s.name;cnt[s.id]=0});
  L.videos.forEach(function(v){cnt[v.series]=(cnt[v.series]||0)+1});
  Object.keys(cnt).forEach(function(k){html+=esc(names[k]||"Other")+': '+cnt[k]+'<br>'});
  var hs={},tb=0;L.videos.forEach(function(v){var k=v.height?v.height+"p":"?";hs[k]=(hs[k]||0)+1;tb+=v.size||0});
  html+='Quality: '+Object.keys(hs).map(function(k){return esc(k)+' x'+hs[k]}).join(" &middot; ")+'<br>Total size: '+(tb/1073741824).toFixed(1)+' GB<br>';
  html+='</div>';
  var fk=Object.keys(fl);
  if(fk.length){html+='<div class="adm-card"><b>Failed videos ('+fk.length+')</b>';fk.forEach(function(k){html+='<br><small>'+esc((fl[k].title||k).slice(0,70))+' &mdash; tried '+fl[k].count+'x: '+esc(fl[k].error||"")+'</small>'});html+='</div>'}
  $("#lib").innerHTML=html;
}

/* ---------------- Series & filters ---------------- */
async function tSeries(g){
  if(needTok())return;
  var r=await gh("/contents/series.txt?ref=main"),sha=r.sha,txt=dec(r.content),sec=null,S={channels:[],series:[],hide:[]};
  txt.split("\n").forEach(function(raw){
    var l=raw.trim();if(!l||l[0]==="#")return;
    var m=/^\[(\w+)\]$/.exec(l);if(m){sec=m[1].toLowerCase();return}
    if(sec&&S[sec])S[sec].push(l);
  });
  if(g!==gen)return;
  $("#adm-c").innerHTML=
  '<label>Febspot channel links (one per line)</label><textarea class="adm-t" id="ta1" placeholder="https://www.febspot.com/your-channel/">'+esc(S.channels.join("\n"))+'</textarea>'+
  '<label>Series (one per line):  Name | keyword, keyword</label><textarea class="adm-t" id="ta2">'+esc(S.series.join("\n"))+'</textarea>'+
  '<small class="hint">A video goes into the first series whose keyword appears in its title. Numbers match whole numbers only ("season 1" will not match "season 12").</small>'+
  '<label>Hide these words in displayed titles (comma separated, nothing is deleted)</label><textarea class="adm-t" id="ta3" style="min-height:5rem">'+esc(S.hide.join("\n"))+'</textarea>'+
  '<small class="hint">Start a word with = to hide only a title segment that is exactly that word.</small>'+
  '<div class="adm-row"><button class="adm-b" id="pv">Preview matches</button><button class="adm-b big" id="sv">Save</button><button class="adm-b big" id="sr">Save and reorganize now</button></div><div id="pvo"></div>';
  async function save(){
    var out="# Bachelor settings (edited from the website admin panel)\n\n[channels]\n"+trimLines($("#ta1").value)+"\n\n[series]\n"+trimLines($("#ta2").value)+"\n\n[hide]\n"+trimLines($("#ta3").value)+"\n";
    var res=await gh("/contents/series.txt",{method:"PUT",body:{message:"Update series settings from the site",content:enc(out),sha:sha,branch:"main"}});
    sha=res.content.sha;
  }
  $("#sv").onclick=async function(){try{await save();say("Saved. It applies on the next sync.","ok")}catch(e){say(e.message,"err")}};
  $("#sr").onclick=async function(){try{await save();await dispatch(false,false);say("Saved. Sync started, opening Logs...","ok");setTimeout(function(){show("logs")},2500)}catch(e){say(e.message,"err")}};
  $("#pv").onclick=async function(){
    try{
      var L=await (await fetch("library.json?t="+Date.now())).json();
      var defs=$("#ta2").value.split("\n").map(function(l){return l.trim()}).filter(function(l){return l&&l[0]!=="#"}).map(function(l){
        var i=l.indexOf("|");return{name:(i<0?l:l.slice(0,i)).trim(),kw:(i<0?"":l.slice(i+1)).split(",").map(nt).filter(Boolean)}});
      var cnt=defs.map(function(){return 0}),other=0;
      L.videos.forEach(function(v){
        var t=" "+nt(v.title)+" ",hit=-1;
        defs.forEach(function(d,i){if(hit>=0)return;d.kw.forEach(function(k){
          if(hit<0&&new RegExp("(?<![a-z0-9])"+k.replace(/[.*+?^${}()|[\]\\]/g,"\\$&")+"(?![0-9])").test(t))hit=i})});
        if(hit<0)other++;else cnt[hit]++;
      });
      $("#pvo").innerHTML='<div class="adm-card"><b>Preview on your '+L.videos.length+' stored videos</b><br>'+defs.map(function(d,i){return esc(d.name)+': '+cnt[i]}).join("<br>")+'<br>Other: '+other+'</div>';
    }catch(e){say(e.message,"err")}
  };
}

/* ---------------- Quality & channel ---------------- */
async function tSettings(g){
  if(needTok())return;
  var v={CHANNEL_URL:await getVar("CHANNEL_URL"),MAX_HEIGHT:await getVar("MAX_HEIGHT")||"4320",RENDITIONS:await getVar("RENDITIONS")||"0"};
  if(g!==gen)return;
  var opts=["1080","1440","2160","4320"].map(function(h){return '<option value="'+h+'"'+(h===v.MAX_HEIGHT?" selected":"")+'>'+h+'p</option>'}).join("");
  $("#adm-c").innerHTML=
  '<label>Febspot channel link</label><input class="adm-t" id="v1" value="'+esc(v.CHANNEL_URL)+'">'+
  '<label>Highest quality to keep</label><select class="adm-s" id="v2">'+opts+'</select>'+
  '<label>Extra lower qualities to build for the player (comma separated, 0 = none)</label><input class="adm-t" id="v3" value="'+esc(v.RENDITIONS)+'">'+
  '<small class="hint">Lower qualities power the player\'s Auto / manual quality switch. Fewer copies means less storage and faster syncs.</small>'+
  '<div class="adm-row"><button class="adm-b big" id="vs">Save</button></div>';
  $("#vs").onclick=async function(){
    try{
      var a=$("#v1").value.trim(),b=$("#v2").value,c=$("#v3").value.trim()||"0";
      if(a)await setVar("CHANNEL_URL",a);
      await setVar("MAX_HEIGHT",b);await setVar("RENDITIONS",c);
      say("Saved. It applies on the next sync.","ok");
    }catch(e){say(e.message,"err")}
  };
}

/* ---------------- Logs ---------------- */
async function tLogs(g){
  $("#adm-c").innerHTML='<div class="adm-row"><button class="adm-b on" id="l1">Activity</button><button class="adm-b" id="l2">Runs</button></div><div id="lc"></div>';
  function sub(w){
    gen++;var n=gen;
    $("#l1").className="adm-b"+(w==="a"?" on":"");$("#l2").className="adm-b"+(w==="r"?" on":"");
    (w==="a"?actView:runList)(n).catch(function(e){say(e.message||String(e),"err")});
  }
  $("#l1").onclick=function(){sub("a")};$("#l2").onclick=function(){sub("r")};
  sub("a");
}
async function actView(g){
  var r=await fetch("https://raw.githubusercontent.com/"+REPO+"/main/data/activity.log?t="+Date.now());
  if(g!==gen)return;
  var lc=$("#lc");
  if(!r.ok){lc.innerHTML='<div class="adm-n">No activity log yet. It is created while the next sync runs.</div>';return}
  var t=await r.text();
  lc.innerHTML='<div class="adm-n">Latest lines from the sync engine. It refreshes itself, but GitHub caches the file for a few minutes, so it can lag.</div><pre class="adm-pre" id="pre">'+esc(t)+'</pre>';
  var p=$("#pre");p.scrollTop=p.scrollHeight;
  setTimeout(function(){if(g===gen)actView(g).catch(function(){})},30000);
}
async function runList(g){
  var d=await gh("/actions/runs?per_page=20");
  if(g!==gen)return;
  var lc=$("#lc");
  lc.innerHTML=(d.workflow_runs||[]).map(function(r){
    return '<button class="adm-run" data-id="'+r.id+'">'+badge(r)+'<b>'+esc(r.name)+' #'+r.run_number+'</b><small>'+esc(r.event)+' &middot; '+esc(when(r.run_started_at||r.created_at))+(r.status==="completed"?' &middot; '+esc(dur(r.run_started_at,r.updated_at)):'')+'</small></button>';
  }).join("")||'<div class="adm-n">No runs yet.</div>';
  lc.onclick=function(e){var b=e.target.closest&&e.target.closest(".adm-run");if(b){gen++;runDetail(b.getAttribute("data-id"),gen,false).catch(function(x){say(x.message,"err")})}};
}
function cleanLog(t,all){
  var L=t.split("\n").map(function(l){return l.replace(/^\d{4}-\d\d-\d\dT[\d:.]+Z ?/,"").replace(/\x1b\[[0-9;]*m/g,"").replace(/^##\[group\]/,"\u25B6 ").replace(/^##\[endgroup\]$/,"")});
  return all?L.join("\n"):L.slice(-500).join("\n");
}
async function runDetail(id,g,all){
  var run=await gh("/actions/runs/"+id),jobs=(await gh("/actions/runs/"+id+"/jobs")).jobs||[];
  if(g!==gen)return;
  var html='<div class="adm-row"><button class="adm-b" id="bk">&lsaquo; All runs</button><a class="adm-b" target="_blank" rel="noopener" href="'+esc(run.html_url)+'">Open on GitHub</a></div>'+
    '<div class="adm-card">'+badge(run)+' <b>'+esc(run.name)+' #'+run.run_number+'</b> &middot; '+esc(when(run.run_started_at||run.created_at))+'</div>';
  var logs=[];
  for(var i=0;i<jobs.length;i++){
    var j=jobs[i];
    html+='<div class="adm-card"><b>'+esc(j.name)+'</b> '+badge(j)+'<br>'+(j.steps||[]).map(function(s){return '<small>'+esc(s.name)+' &mdash; '+esc(s.conclusion||s.status)+'</small>'}).join("<br>")+'</div>';
    if(j.status==="completed"&&ls("ghtoken")){
      var r=await gh("/actions/jobs/"+j.id+"/logs",{raw:true});
      if(r.ok)logs.push({name:j.name,text:cleanLog(await r.text(),all)});
    }
  }
  if(g!==gen)return;
  logs.forEach(function(l){html+='<b>Log: '+esc(l.name)+'</b><pre class="adm-pre">'+esc(l.text)+'</pre>'});
  if(!all&&logs.length)html+='<div class="adm-row"><button class="adm-b" id="all">Show the whole log</button></div>';
  if(run.status!=="completed")html+='<div class="adm-n">GitHub only provides the full log after a job finishes. Use the Activity view to follow a running sync.</div>';
  if(run.status==="completed"&&!ls("ghtoken"))html+='<div class="adm-n">Connect a token to read full logs.</div>';
  $("#lc").innerHTML=html;$("#lc").onclick=null;
  $("#bk").onclick=function(){gen++;runList(gen).catch(function(e){say(e.message,"err")})};
  var a=$("#all");if(a)a.onclick=function(){gen++;runDetail(id,gen,true).catch(function(e){say(e.message,"err")})};
  if(run.status!=="completed")setTimeout(function(){if(g===gen)runDetail(id,g,all).catch(function(){})},10000);
}
})();
