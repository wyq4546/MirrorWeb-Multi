const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const elements={},sockets=[];
function element(){
 const children={};
 return {content:{firstElementChild:{cloneNode:element}},querySelector:s=>children[s]??=element(),
 classList:{toggle(){}},append(){},focus(){},setPointerCapture(){},
 getBoundingClientRect:()=>({left:0,top:0,width:200,height:400})};
}
const ctx={window:{},location:{host:'localhost'},setInterval(){},document:{
 getElementById:id=>elements[id]??=element(),querySelectorAll:()=>[]},
 WebSocket:class{
  constructor(url){this.url=url;this.readyState=1;this.out=[];sockets.push(this)}
  send(s){this.out.push(JSON.parse(s))}
  emit(m){this.onmessage({data:JSON.stringify(m)})}
 }};
for(const f of ['keymap','wall'])vm.runInNewContext(fs.readFileSync('web/'+f+'.js','utf8'),ctx);
sockets[0].emit({type:'devices',devices:['A','B','C'].map(udid=>({udid}))});
const cards=vm.runInNewContext('list()',ctx);
elements.quality.value='800,18,70';
elements.all.onchange({target:{checked:true}});
elements.start.onclick();
for(const ws of sockets.slice(1)){
 ws.emit({type:'hello',state:{bridge:{}}});
 assert.equal(ws.out[0].cmd,'start');
 ws.emit({type:'state',state:{session:{},bridge:{running:true,ready:true}}});
}
const [a,b,c]=cards;
c.check.checked=false;
elements.sync.checked=true;
const ev={button:0,pointerId:7,clientX:100,clientY:100};
a.canvas.onpointerdown(ev);
a.canvas.onpointermove({...ev,clientY:300});
b.check.checked=false;b.check.onchange();
for(const card of [a,b]){
 assert.deepEqual(card.ws.out.slice(1).map(m=>m.points[0].action),['down','move','up']);
 assert.equal(card.ws.out[2].points[0].normalizedY,.75);
}
assert.equal(c.ws.out.length,1);
elements.sync.checked=false;
a.canvas.onpointerdown(ev);a.canvas.onpointerup(ev);
assert.equal(a.ws.out.length,6);
assert.equal(b.ws.out.length,4);
console.log('PASS: 3 devices, normalized swipe, selection changes, single control');

for (const card of cards) assert.equal(card.ws.out[0].phoneAudio,true);
assert.equal(a.sound.hidden,true);
a.route.value='pc';
a.route.onchange();
assert.equal(a.ws.out.at(-1).phoneAudio,false);
assert.equal(a.sound.hidden,false);
assert.equal(b.phoneAudio,true);
a.route.value='phone';
a.route.onchange();
assert.equal(a.ws.out.at(-1).phoneAudio,true);
assert.equal(a.sound.hidden,true);
console.log('PASS: USB phone audio default and per-device output switching');
