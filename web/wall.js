'use strict';
const $=id=>document.getElementById(id), cards=new Map(), list=()=>[...cards.values()];
const selected=()=>list().filter(c=>c.check.checked);
const url='ws://'+location.host+'/ws';
let active,hub,gesture,keys=new Set(),keyTargets=[];
const note=t=>$('notice').textContent=t;
let sequence=0;
function trace(action,c=active,details={}){
  if(hub?.readyState!==1)return;
  hub.send(JSON.stringify({cmd:'trace',action,device:c?.id.slice(-5),clientTime:Date.now(),
    visible:!document.hidden,selected:selected().length,...details}));
}
document.addEventListener?.('click',event=>{
  const button=event.target.closest('button');
  if(!button)return;
  const card=list().find(c=>c.row.contains(button)||c.el.contains(button));
  trace('click',card,{target:button.id||button.dataset.key||button.classList[0]});
},true);
document.addEventListener?.('change',event=>{
  const el=event.target;
  if(el.type==='checkbox'||el.id==='quality'){
    trace('change',list().find(c=>c.check===el),{target:el.id||'selectDevice',enabled:el.checked});
  }
});
document.addEventListener?.('visibilitychange',()=>trace('visibility'));
function send(c,msg){
  if(c?.ws?.readyState!==1)return;
  if(msg.cmd!=='presented'){
    msg.seq=++sequence;
    msg.clientTime=Date.now();
  }
  if(['touch','button','keys','paste'].includes(msg.cmd))c.lastInput=Date.now();
  c.ws.send(JSON.stringify(msg));
}
function targets(){
  return ($('sync').checked?selected():[active]).filter(c=>c?.ready && c.live && !c.stale && !c.recovering);
}
function dispatch(group,msg){for(const c of group)send(c,msg)}
function release(){
  if(gesture)finish(gesture.point);
  if(keys.size)dispatch(keyTargets,{cmd:'keys',usages:[]});
  keys.clear();keyTargets=[];
}
function update(){
  const n=selected().length, group=targets();
  $('empty').hidden=cards.size>0;
  $('stats').textContent=cards.size+' 台设备 · '+list().filter(c=>c.live).length+' 台投屏 · 已选 '+n;
  $('all').checked=n>0&&n===cards.size;
  $('all').indeterminate=n>0&&n<cards.size;
  for(const id of ['start','stop','control'])$(id).disabled=!n;
  $('target').textContent=$('sync').checked?'同步 '+group.length+' / '+n+' 台':'单独控制';
  document.querySelectorAll('[data-key],#paste').forEach(b=>b.disabled=!group.length);
  for(const c of list()){
    c.el.hidden=active!==c;
    c.row.classList.toggle('active',active===c);
    c.choose.ariaPressed=String(active===c);
    c.play.textContent=c.live||c.recovering?'停止':'投屏';
    c.play.disabled=!!c.pending;
    c.bridge.disabled=!c.live||!!c.recovering;
    c.bridge.textContent=c.running?'断开':'反控';
    c.route.hidden=c.wireless;
    c.route.disabled=!!c.pending;
    c.route.value=c.phoneAudio?'phone':'pc';
    c.sound.hidden=c.phoneAudio;
    c.sound.disabled=!c.live||c.phoneAudio;
    const paused=c===active && player?.context.state==='suspended';
    c.sound.textContent=c.muted||paused?'开启声音':'静音';
    c.shot.disabled=!c.live;
    c.status.textContent=c.ready?'反控就绪':c.running?'反控连接中':c.live?'投屏中':c.pending?'正在启动':'待机';
    c.info.textContent=[c.wireless?'无线':'USB',c.id.slice(-5),c.status.textContent].join(' · ');
    c.placeholder.textContent=c.live||c.pending?'等待投屏':'点击「投屏」查看设备画面';
    c.recover.hidden=!c.live || !!c.recovering;
    if(c.stale || c.recovering){
      c.status.textContent=c.recovering?'正在重新取流':'画面已暂停';
      c.info.textContent=c.id.slice(-5)+' · '+c.status.textContent;
      c.placeholder.textContent=c.recovering?'正在重新连接投屏…':'画面已暂停，等待新帧或点击「重新取流」';
    }
  }
}
function focusCard(c){
  if(active===c)return;
  release();
  if(active?.live)send(active,{cmd:'set_video',audio:false});
  closeAudio();
  active=c;
  if(c.live)send(c,{cmd:'set_video',audio:!c.muted});
  update();
}
let player;
function closeAudio(){
  if(!player)return;
  player.context.close().catch(()=>{});
  player=null;
}
async function playAudio(c,buf){
  if(c!==active || c.phoneAudio || c.muted || buf.byteLength<=17)return;
  const header=new DataView(buf);
  const rate=header.getUint32(1,true), channels=header.getUint16(5,true);
  try{
    if(header.getUint16(7,true)!==16)throw new Error('音频格式不支持');
    if(!player || player.rate!==rate || player.channels!==channels){
      closeAudio();
      const context=new AudioContext({sampleRate:rate,latencyHint:'interactive'});
      const current=player={context,rate,channels};
      await context.audioWorklet.addModule('/audio-worklet.js');
      if(current!==player)return;
      current.node=new AudioWorkletNode(context,'pcm-ring',{
        numberOfInputs:0,numberOfOutputs:1,outputChannelCount:[channels]
      });
      current.node.connect(context.destination);
      if(context.state==='suspended'){
        c.audioInfo.textContent='浏览器暂停了声音，请点击「开启声音」。';
        c.sound.textContent='开启声音';
        await context.resume();
        if(current!==player)return;
        c.audioInfo.textContent='';
        update();
      }
    }
    if(!player.node || player.context.state!=='running')return;
    const buffer=buf.slice(17);
    player.node.port.postMessage({type:'pcm',buffer,channels},[buffer]);
  }catch(error){
    if(c!==active || c.muted)return;
    c.audioInfo.textContent='声音播放失败：'+error.message;
    c.muted=true;
    closeAudio();
    send(c,{cmd:'set_video',audio:false});
    update();
  }
}
function quality(){
  const [maxLongEdge,maxFps,jpegQuality]=$('quality').value.split(',').map(Number);
  return {maxLongEdge,maxFps,jpegQuality};
}
function start(c){
  if(c.live||c.pending)return;
  if(!c.open){c.pending=true;c.error.textContent='';connect(c);update();return}
  c.error.textContent='';c.pending=true;
  const codec=window.VideoDecoder && !c.avcFailed?'h264':'jpeg';
  send(c,{cmd:'start',interactive:true,codec,wireless:c.wireless,phoneAudio:c.phoneAudio,audio:c===active&&!c.muted,localAudio:false,...quality()});update();
}
function stop(c){
  release();
  c.recovering=false;
  c.restoreControl=false;
  c.retries=0;
  if(c.pending&&!c.open){c.pending=false;c.ws.intentional=true;c.ws?.close();return}
  if(c.live||c.pending){send(c,{cmd:'stop'});c.pending=true;c.stopping=true}
}
function control(c){
  if(!c.live||c.running)return;
  c.error.textContent='';
  send(c,{cmd:'bridge_start',mode:c.wireless?'wireless':'usb'});
}
function clearFrame(c){
  closeDecoder(c);
  c.lastInput=null;
  c.failureSince=null;
  c.source=null;
  c.lastMedia=null;
  c.audioActive=false;
  c.drawLag=0;
  c.codec='';
  if(c===active)closeAudio();
  c.bridgeInfo.textContent='';
  c.audioInfo.textContent='';
  c.renderMs=null;
  c.lastFrame=null;
  c.stale=false;
  c.latest=null;
  c.drawing=false;
  c.epoch++;
  if(!c.recovering)c.canvas.hidden=true;
  c.placeholder.hidden=false;c.fps.textContent='';c.frames=0;
}
function recover(c,reason='manual'){
  if(!c.live || c.recovering || c.stopping || !c.open)return;
  trace('recovery_start',c,{reason});
  release();
  c.restoreControl=c.restoreControl || c.running || c.ready;
  c.recovering='stopping';
  c.recoveryStarted=Date.now();
  c.retries=(c.retries||0)+1;
  c.error.textContent='';
  clearFrame(c);
  send(c,{cmd:'stop'});
  update();
}
function trackSource(c,session,now){
  const status=session?.status;
  if(!status)return;
  const previous=c.source;
  c.usbCompatibility=session.usbCompatibility;
  c.handshaking=status.state==='handshaking';
  if(!previous || status.videoFrames!==previous.videoFrames)c.videoProgress=now;
  if(!previous || previous.audioPackets!==status.audioPackets || previous.videoFrames!==status.videoFrames){
    c.lastMedia=now;
  }
  if(previous && status.audioPackets>previous.audioPackets)c.audioActive=true;
  c.source={videoFrames:status.videoFrames,audioPackets:status.audioPackets,sent:session.framesSent};
  const stopped=status.state==='error' || status.state==='stopped';
  const silent=c.audioActive && now-c.lastMedia>6500 && c.lastInput>c.lastMedia;
  if(stopped || (silent && !c.handshaking))c.failureSince??=now;
  else c.failureSince=null;

  // The device still sends frames. Repair the browser path without dropping USB.
  if(c.codec==='H.264' && previous && session.framesSent>previous.sent &&
      now-c.lastFrame>1500 && !document.hidden && !c.recovering){
    if(++c.drawLag>=2 && !c.avcFailed){
      c.avcFailed=true;
      send(c,{cmd:'set_video',codec:'jpeg'});
    }
  }else c.drawLag=0;
}
function checkStream(c,now){
  if(c.recovering && now-c.recoveryStarted>35000){
    trace('recovery_timeout',c,{phase:c.recovering});
    c.recovering=false;
    c.stale=true;
    c.pending=false;
    c.error.textContent='重新取流超时，请停止投屏后重试。';
    update();
    return;
  }
  if(!c.live || c.stopping || c.recovering)return;
  const gap=now-(c.lastFrame??c.liveSince);
  const failed=c.failureSince!=null && now-c.failureSince>=2000;
  const unconfirmed=c.lastInput!=null && c.lastInput>(c.lastFrame??0) && now-c.lastInput>1800;
  const waiting=c.lastFrame==null && gap>=10000;
  if(!failed && !waiting && !(unconfirmed && gap>1800))return;
  if(!c.stale){
    trace('stale',c,{reason:failed?'source_error':waiting?'no_first_frame':'input_without_frame',ageMs:gap});
    release();
    c.stale=true;
    c.renderMs=null;
    c.stableSince=null;
    c.placeholder.hidden=false;
    c.fps.textContent='0 FPS';
    update();
  }
  // Valeria can renegotiate the video stream in-place while USB and HID stay live.
  const grace=c.usbCompatibility?15000:6500;
  const videoStuck=unconfirmed && !c.handshaking && now-c.lastInput>grace && now-c.videoProgress>6000 &&
    c.source?.videoFrames>0 && c.audioActive && now-c.lastMedia<2500;
  if(c===active && !document.hidden){
    if(failed && (c.retries||0)<2)recover(c,'source_error');
    else if(videoStuck && !c.retries)recover(c,'video_stopped_audio_live');
  }
}
setInterval(()=>list().forEach(c=>checkStream(c,Date.now())),300);
function closeDecoder(c){
  if(c.decoder && c.decoder.state!=='closed')c.decoder.close();
  c.decoder=null;
  c.decodePending?.reject(new Error('decoder closed'));
  c.decodePending=null;
}
function decodeAvc(c,buf,stamp,key){
  if(!c.decoder){
    if(!key)throw new Error('missing key frame');
    const decoder=new VideoDecoder({
      output(frame){
        if(c.decoder===decoder && c.decodePending)c.decodePending.resolve(frame);
        else frame.close();
      },
      error(error){
        if(c.decoder===decoder)c.decodePending?.reject(error);
      }
    });
    c.decoder=decoder;
    decoder.configure({codec:'avc1.42C02A',optimizeForLatency:true});
  }
  return new Promise((resolve,reject)=>{
    const timer=setTimeout(()=>reject(new Error('decoder timeout')),800);
    c.decodePending={
      resolve(frame){clearTimeout(timer);resolve(frame)},
      reject(error){clearTimeout(timer);reject(error)}
    };
    c.decoder.decode(new EncodedVideoChunk({
      type:key?'key':'delta',timestamp:stamp*1000,data:new Uint8Array(buf,13)
    }));
  });
}
async function binary(c,buf){
  const kind=new Uint8Array(buf)[0];
  if(c.recovering==='stopping' && kind!==3)return;
  if(kind===2)return playAudio(c,buf);
  if(kind===3){
    const a=document.createElement('a');
    a.href=URL.createObjectURL(new Blob([buf.slice(5)],{type:'image/jpeg'}));
    a.download='Mirror-'+c.id.slice(-6)+'-'+Date.now()+'.jpg';a.click();
    setTimeout(()=>URL.revokeObjectURL(a.href),3000);return;
  }
  const avc=kind===5 || kind===6;
  if(kind!==1 && kind!==4 && !avc)return;
  const epoch=c.epoch;
  const stamp=kind!==1?Number(new DataView(buf).getBigUint64(5,true)):null;
  const ws=c.ws;
  let drawn=false;
  const acknowledge=()=>{
    if(stamp!==null && c.ws===ws && epoch===c.epoch)send(c,{cmd:'presented',stamp,drawn});
  };
  if(c.drawing){
    c.latest=buf;
    return;
  }
  c.drawing=true;
  try{
    const img=avc?await decodeAvc(c,buf,stamp,kind===5):
      await createImageBitmap(new Blob([new Uint8Array(buf,13)],{type:'image/jpeg'}));
    try{
      if(epoch!==c.epoch)return;
      c.decodePending=null;
      c.codec=avc?'H.264':'JPEG';
      const width=img.displayWidth||img.width, height=img.displayHeight||img.height;
      const v=c.canvas;
      if(v.width!==width||v.height!==height){
        v.width=width;
        v.height=height;
        v.style.setProperty('--ratio',String(width/height));
      }
      if(!c.renderer)c.renderer=v.getContext('2d',{alpha:false,desynchronized:true});
      c.renderer.drawImage(img,0,0);
      drawn=true;
      if(stamp!==null){
        const elapsed=Math.max(0,Date.now()-stamp);
        c.renderMs=c.renderMs==null?elapsed:c.renderMs*0.8+elapsed*0.2;
      }
      v.hidden=false;c.placeholder.hidden=true;c.frames++;
      if(c.lastFrame==null || c.stale || c.recovering)trace('fresh_frame',c,{codec:c.codec});
      c.lastFrame=Date.now();
      c.lastInput=null;
      c.stableSince??=c.lastFrame;
      if(c.lastFrame-c.stableSince>10000)c.retries=0;
      if(c.stale || c.recovering){
        c.error.textContent='';
        c.stale=false;
        c.recovering=false;
        if(c.restoreControl)control(c);
        c.restoreControl=false;
        update();
      }
    }finally{img.close()}
  }catch(error){
    if(epoch!==c.epoch)return;
    trace('decode_error',c,{reason:error.name,codec:avc?'H.264':'JPEG'});
    if(avc){
      closeDecoder(c);
      c.avcFailed=true;
      send(c,{cmd:'set_video',codec:'jpeg'});
    }else c.error.textContent='画面解码失败';
  }finally{
    acknowledge();
    if(epoch===c.epoch){
      c.drawing=false;
      const latest=c.latest;
      c.latest=null;
      if(latest)binary(c,latest);
    }
  }
}
function connect(c){
  const ws=c.ws=new WebSocket(url+'/device?id='+encodeURIComponent(c.id));
  ws.binaryType='arraybuffer';
  ws.onmessage=e=>{
    if(c.ws!==ws||ws.readyState!==1)return;
    if(typeof e.data!=='string')return binary(c,e.data);
    const m=JSON.parse(e.data);
    if(m.state){
      const s=m.state;
      if(typeof s.session?.phoneAudio==='boolean')c.phoneAudio=s.session.phoneAudio;
      trackSource(c,s.session,Date.now());
      if(!c.live && s.session){
        c.liveSince=Date.now();
        c.stableSince=null;
      }
      if(!c.ready && s.bridge.ready && c===active)note('');
      if(c.ready&&!s.bridge.ready)release();
      c.open=true;c.live=!!s.session;c.running=s.bridge.running;c.ready=s.bridge.ready;
      if(c.ready)c.bridgeInfo.textContent='';
      if(!c.live)clearFrame(c);
      c.pending=false;
      if(c.recovering==='stopping' && !c.live && !c.stopping){
        c.recovering='starting';
        c.recoveryStarted=Date.now();
        start(c);
      }
      if(m.type==='hello')start(c);
      if(!c.live&&c.stopping){c.stopping=false;c.open=false;ws.intentional=true;ws.close()}
      if(s.session?.status?.state==='error'){
        c.error.textContent=s.session.status.message;
        if(c.recovering==='starting')c.recovering=c.restoreControl=false;
      }
    }
    if(m.type==='error'||m.type==='busy'){c.error.textContent=m.message;c.pending=false;if(!c.live){c.open=false;ws.close()}}
    if(m.type==='bridge' && m.event){
      const event=m.event;
      if(event.event==='ready'||event.code==='bridge_stopped')c.bridgeInfo.textContent='';
      else if(event.code==='bridge_exited'){
        if(!c.bridgeInfo.textContent)c.bridgeInfo.textContent='反控已退出，请重新连接。';
      }else if(['status','error'].includes(event.event)){
        c.bridgeInfo.textContent='反控 · '+(event.message||event.code);
      }
    }
    update();
  };
  ws.onclose=()=>{
    if(c.ws!==ws)return;
    trace('socket_closed',c,{enabled:!!ws.intentional});
    c.recovering=c.restoreControl=false;
    c.stopping=false;
    release();c.open=c.live=c.running=c.ready=c.pending=false;clearFrame(c);
    if(c.open===false && !c.error.textContent && !ws.intentional)c.error.textContent='连接断开，点击投屏重试';
    update();
  };
}
function point(e,v,action){
  const r=v.getBoundingClientRect(),clamp=x=>Math.min(1,Math.max(0,x));
  return {pointerId:1,action,normalizedX:clamp((e.clientX-r.left)/r.width),normalizedY:clamp((e.clientY-r.top)/r.height)};
}
function touch(p){gesture.point=p;dispatch(gesture.group,{cmd:'touch',points:[p]})}
function finish(p){
  if(gesture.timer)clearTimeout(gesture.timer);
  touch({...p,action:'up'});
  gesture=null;
}
function wheelSwipe(e,c){
  if(e.ctrlKey || e.metaKey || !e.deltaY || c!==active)return;
  const group=targets();
  if(!group.includes(c)){
    note(c.ready?'同步控制需要先勾选当前手机。':'请等待反控就绪后再滚动。');
    return;
  }
  e.preventDefault();
  if(gesture)return;
  trace('wheel',c,{target:e.deltaY>0?'down':'up'});
  const direction=Math.sign(e.deltaY);
  const start={pointerId:1,action:'down',normalizedX:0.5,normalizedY:0.5+direction*0.24};
  const swipe={group,v:c.canvas,wheel:true};
  gesture=swipe;
  touch(start);
  let step=0;
  function advance(){
    if(gesture!==swipe)return;
    step++;
    const y=start.normalizedY-direction*0.48*step/10;
    touch({...start,action:'move',normalizedY:y});
    if(step===10)finish(swipe.point);
    else swipe.timer=setTimeout(advance,16);
  }
  swipe.timer=setTimeout(advance,16);
}
function bindInput(c){
  const v=c.canvas;
  v.title='按住左键拖动，或滚动滚轮上下滑动';
  v.onwheel=e=>wheelSwipe(e,c);
  v.onpointerdown=e=>{
    if(gesture?.wheel)release();
    if(gesture||e.button!==0)return;
    focusCard(c);v.focus({preventScroll:true});
    const group=targets();
    if(!group.includes(c)){trace('input_blocked',c);note('请先开启反控。同步模式下请在已勾选且反控就绪的手机上操作。');return}
    e.preventDefault?.();
    v.setPointerCapture(e.pointerId);
    gesture={group,id:e.pointerId,v};touch(point(e,v,'down'));
  };
  const matches=e=>gesture?.v===v&&gesture.id===e.pointerId;
  v.onpointermove=e=>{
    if(!matches(e))return;
    e.preventDefault?.();
    const move=point(e,v,'move');
    const now=e.timeStamp;
    if(now-gesture.lastMove<10)return;
    gesture.lastMove=now;
    touch(move);
  };
  v.onpointerup=e=>{if(matches(e))finish(point(e,v,'up'))};
  v.onpointercancel=v.onlostpointercapture=e=>{if(matches(e))release()};
  v.onblur=release;
}
function displayName(c,alias){
  c.name=alias || c.originalName;
  c.row.querySelector('b').textContent=c.name;
  c.el.querySelector('b').textContent=c.name;
  c.choose.title=c.name+' · '+c.id;
  c.row.querySelector('.rename').title='改名 · '+c.name;
}
function editName(c){
  release();
  const dialog=$('renameDialog'), input=$('alias');
  input.value=c.name;
  input.placeholder=c.originalName;
  $('renameError').textContent='';
  $('renameForm').onsubmit=event=>{
    event.preventDefault();
    trace('rename',c);
    const alias=input.value.trim();
    try{
      if(alias && alias!==c.originalName) localStorage.setItem(c.aliasKey,alias);
      else localStorage.removeItem(c.aliasKey);
    }catch{
      $('renameError').textContent='保存失败，请检查浏览器的本地存储权限。';
      return;
    }
    const current=cards.get(c.id);
    if(current) displayName(current,alias);
    dialog.close();
  };
  dialog.showModal();
  input.select();
}
$('cancelRename').onclick=()=>$('renameDialog').close();
function add(d){
  const el=$('card').content.firstElementChild.cloneNode(true),q=s=>el.querySelector(s);
  const row=$('row').content.firstElementChild.cloneNode(true);
  const c={el,id:d.udid,originalName:d.name||'iPhone',aliasKey:'mirrorweb.alias.'+d.udid,
    wireless:/network|airplay/i.test(d.connectionType),
    canvas:q('canvas'),placeholder:q('.screen span'),play:q('.play'),bridge:q('.bridge'),shot:q('.shot'),
    route:q('.route'),sound:q('.sound'),recover:q('.recover'),audioInfo:q('.audioInfo'),bridgeInfo:q('.bridgeInfo'),muted:false,
    row,check:row.querySelector('input'),choose:row.querySelector('.choose'),info:row.querySelector('small'),
    status:q('em'),error:q('.error'),fps:q('.fps'),epoch:0,frames:0};
  let alias;
  try{alias=window.localStorage?.getItem(c.aliasKey)}catch{ /* 使用设备原名 */ }
  displayName(c,alias);
  row.querySelector('.rename').onclick=()=>editName(c);
  c.choose.onclick=()=>focusCard(c);
  $('devices').append(row);
  cards.set(c.id,c);$('grid').append(el);
  q('small').textContent=c.id.slice(-5);el.title=c.id;
  el.onpointerdown=()=>focusCard(c);
  c.check.onchange=()=>{release();update()};
  c.play.onclick=()=>c.live||c.recovering?stop(c):start(c);
  c.recover.onclick=()=>recover(c);
  c.phoneAudio=!c.wireless;
  c.route.onchange=()=>{
    c.phoneAudio=c.route.value==='phone';
    if(c===active)closeAudio();
    c.muted=false;
    c.audioInfo.textContent='';
    if(c.live)send(c,{cmd:'set_video',phoneAudio:c.phoneAudio,audio:c===active});
    update();
  };
  c.sound.onclick=()=>{
    if(player?.context.state==='suspended'){
      player.context.resume();
      return;
    }
    c.muted=!c.muted;
    c.audioInfo.textContent='';
    if(c.muted)closeAudio();
    send(c,{cmd:'set_video',audio:!c.muted});
    update();
  };
  c.bridge.onclick=()=>{release();if(c.running)send(c,{cmd:'bridge_stop'});else control(c)};
  c.shot.onclick=()=>send(c,{cmd:'screenshot'});
  q('.zoom').onclick=()=>{el.classList.toggle('large');el.scrollIntoView({block:'center'})};
  bindInput(c);if(!active)focusCard(c);
}
function scan(){send({ws:hub},{cmd:'devices',refreshMetadata:true});note('正在识别设备…')}
function discovery(){
  hub=new WebSocket(url+'/wall');
  hub.onopen=()=>{trace('connected');$('net').textContent='● 服务在线';scan()};
  hub.onclose=()=>{$('net').textContent='服务断开 · 重连中';setTimeout(discovery,2500)};
  hub.onmessage=e=>{
    if(typeof e.data!=='string')return;
    const m=JSON.parse(e.data);if(m.type!=='devices')return;
    if(m.message){note(m.message);return}
    const ids=new Set();
    for(const d of m.devices){
      if(!d.udid)continue;
      ids.add(d.udid);const c=cards.get(d.udid);
      if(!c)add(d);
    }
    for(const c of list())if(!ids.has(c.id)&&!c.live&&!c.pending){
      release();c.ws?.close();c.el.remove();c.row.remove();cards.delete(c.id);if(active===c)active=list()[0];
    }
    note(m.devices.some(d=>!d.udid)?'部分设备缺少标识，请解锁并信任电脑。':'');
    update();
  };
}
$('all').onchange=e=>{release();list().forEach(c=>c.check.checked=e.target.checked);update()};
$('sync').onchange=()=>{release();update()};
$('scan').onclick=scan;
$('start').onclick=()=>selected().forEach(start);
$('control').onclick=()=>{selected().forEach(control);note('已向投屏中的设备请求反控，请等待状态变为「反控就绪」。')};
$('stop').onclick=()=>selected().forEach(stop);
$('quality').onchange=()=>dispatch(list().filter(c=>c.live),{cmd:'set_video',...quality()});
document.querySelectorAll('[data-key]').forEach(b=>b.onclick=()=>dispatch(targets(),{cmd:'button',name:b.dataset.key,state:'press'}));
$('paste').onclick=()=>{if($('text').value)dispatch(targets(),{cmd:'paste',text:$('text').value})};
window.onblur=release;
window.onkeydown=e=>{
  if(e.target!==active?.canvas||e.repeat)return;
  const k=window.MirrorKeymap.HID_USAGE_BY_CODE[e.code];if(k===undefined)return;
  if(!keys.size)keyTargets=targets();
  if(!keyTargets.includes(active))return;
  e.preventDefault();keys.add(k);dispatch(keyTargets,{cmd:'keys',usages:[...keys]});
};
window.onkeyup=e=>{
  if(keys.delete(window.MirrorKeymap.HID_USAGE_BY_CODE[e.code]))dispatch(keyTargets,{cmd:'keys',usages:[...keys]});
};
setInterval(()=>{
  for(const c of list()){
    if(c.live){
      trace('render',c,{fps:c.frames,codec:c.codec,renderMs:c.frames?Math.round(c.renderMs):null,
        ageMs:c.lastFrame?Date.now()-c.lastFrame:null});
      const canvas=c.canvas;
      const size=canvas.hidden?'':canvas.width+' × '+canvas.height+' · ';
      const timing=!c.frames||c.renderMs==null?'':' · 本机 '+Math.round(c.renderMs)+' ms';
      const rate=!c.frames && c.lastFrame && !c.stale && !c.recovering?'等待画面变化':c.frames+' FPS';
      c.fps.textContent=[c.codec,size+rate+timing].filter(Boolean).join(' · ');
      c.fps.title='电脑开始取帧到浏览器提交绘制的平滑平均耗时';
    }
    c.frames=0;
  }
},1000);
update();discovery();
