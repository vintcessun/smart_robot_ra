/* 积木 ⇄ RobotIR 的转换 —— **和页面交互分开的一份**，因为它要能单独测。
 *
 * 这里面没有一行 DOM：给它一个 Blockly workspace（浏览器里的、或者 Node 里 headless 的
 * `new Blockly.Workspace()`），它就能
 *
 *     irFromWorkspace(ws, name)  画布 → RobotIR
 *     loadIR(ws, doc)            RobotIR → 画布
 *
 * 于是 `blocks_smoke.py` 可以在 Node 里拿**真的 Blockly** 把一批程序来回转，再把转出来
 * 的 IR 丢给 Python 那边的校验器 —— 「网页能不能生成出后端不认的 IR」这个问题，
 * 就从"上线之后靠人点"变成了一条断言。
 *
 * 浏览器和 Node 都要用，所以既挂 window 也挂 module.exports（UMD 的穷人版）。
 */
(function (root, factory) {
  const api = factory(root.Blockly || (typeof Blockly !== 'undefined' ? Blockly : null));
  if (typeof module === 'object' && module.exports) module.exports = api;
  root.BlocksIR = api;
  Object.assign(root, api);        /* 页面里直接按名字用，不写前缀 */
})(typeof globalThis !== 'undefined' ? globalThis : this, function (Blockly) {
'use strict';
let META = {faces: [], sequences: [], joints: [], games: [], pages: [], ir_version: 2};
function setMeta(m) { META = Object.assign(META, m || {}); }

/* ══ 1. 自定义积木 ══
   只定义"机器人特有"的那些；控制流、变量、数学、文本一律用 Blockly 自带的标准积木 ——
   那些积木几百万小孩已经认得，行为也比自己写的稳，没有理由重造。 */
const DROP=(list,fallback)=>list.length?list.map(x=>[String(x),String(x)]):[[fallback,fallback]];

/* Blockly 11 把调色板挪出了核心（搬去 @blockly/field-colour 插件）。不注册的话
   `field_colour` 根本造不出来，「灯变成 X」那块积木**一声不吭地**把颜色变成 null ——
   积木还在、程序照跑、灯不亮。所以插件缺了就当场报错，别留着悄悄坏。
   注册一次就够，Blockly 的注册表重复注册会抛。 */
let colourReady=false;
function registerColourField(){
  if(colourReady) return;
  const reg=typeof globalThis.registerFieldColour==='function' && globalThis.registerFieldColour;
  if(!reg) throw new Error('少了 /vendor/blockly/field-colour.js —— 没有它，灯的颜色会丢');
  reg(); colourReady=true;
}

function defineBlocks(){
  registerColourField();
  const faces=DROP(META.faces.map(f=>f.name||f), 'happy');
  const seqs=DROP(META.sequences, '（还没有动作）');
  const games=DROP(META.games, 'menu');
  const pages=META.pages.length?META.pages.map(p=>[p.what.split('：')[0]||p.id,p.id]):[['概览','home']];
  const joints=META.joints.length?META.joints.map(j=>[`${j.id} ${j.name}`,String(j.id)])
                                 :[['51 head','51']];
  const defs=[
    {type:'rs_say', message0:'说 %1', args0:[{type:'input_value',name:'TEXT'}],
     colour:270, tooltip:'让机器人说一句话'},
    {type:'rs_face', message0:'换表情 %1', args0:[{type:'field_dropdown',name:'NAME',options:faces}],
     colour:30, tooltip:'切换肚子上那块屏的表情'},
    {type:'rs_sequence', message0:'做一整套动作 %1 倍速 %2',
     args0:[{type:'field_dropdown',name:'NAME',options:seqs},
            {type:'input_value',name:'SCALE',check:'Number'}],
     colour:160, tooltip:'放动作库里的一整段（走路/招手…）'},
    {type:'rs_joint', message0:'把关节 %1 转到 %2 度 用时 %3 毫秒',
     args0:[{type:'field_dropdown',name:'ID',options:joints},
            {type:'input_value',name:'ANGLE',check:'Number'},
            {type:'input_value',name:'MS',check:'Number'}],
     colour:160, tooltip:'转单个舵机（0-240 度）'},
    {type:'rs_move', message0:'%1 走 %2 米',
     args0:[{type:'field_dropdown',name:'DIR',options:[['向前','forward'],['向后','backward']]},
            {type:'input_value',name:'DIST',check:'Number'}],
     colour:160},
    {type:'rs_turn', message0:'向 %1 转 %2 度',
     args0:[{type:'field_dropdown',name:'DIR',options:[['左','left'],['右','right']]},
            {type:'input_value',name:'DEG',check:'Number'}],
     colour:160},
    {type:'rs_led', message0:'灯变成 %1', args0:[{type:'field_colour',name:'COLOR',colour:'#00e5ff'}],
     colour:330},
    {type:'rs_wait', message0:'等 %1 秒', args0:[{type:'input_value',name:'SEC',check:'Number'}],
     colour:60},
    {type:'rs_game', message0:'屏幕上打开 %1',
     args0:[{type:'field_dropdown',name:'NAME',options:games}], colour:330},
    {type:'rs_page', message0:'大屏切到 %1',
     args0:[{type:'field_dropdown',name:'PAGE',options:pages}], colour:330},
    {type:'rs_forever', message0:'一直重复', message1:'%1',
     args1:[{type:'input_statement',name:'BODY'}], colour:120, tooltip:'演示时最多转 200 圈'},
  ];
  defs.forEach(d=>{
    Blockly.Blocks[d.type]={init:function(){
      this.jsonInit({...d, previousStatement:null, nextStatement:null,
                     inputsInline:d.type!=='rs_forever'});
    }};
  });
  /* 「看到…吗」是一个**值**积木，所以可以塞进 if 的条件、和别的条件用「且/或」拼起来 ——
     这正是原来那套 `if_sees` 做不到的（它只能整块用）。 */
  Blockly.Blocks['rs_sees']={init:function(){
    this.jsonInit({type:'rs_sees', message0:'看到 %1 吗',
      args0:[{type:'input_value',name:'OBJ'}], output:'Boolean', colour:210,
      inputsInline:true, tooltip:'问一次摄像头（要联网的视觉认知）'});
  }};
}

/* ══ 2. 工具箱 ══ */
function toolbox(){
  const b=(type,extra)=>({kind:'block',type,...(extra||{})});
  const num=(n)=>({shadow:{type:'math_number',fields:{NUM:n}}});
  const txt=(t)=>({shadow:{type:'text',fields:{TEXT:t}}});
  return {kind:'categoryToolbox',contents:[
    {kind:'category',name:'🤖 说话 / 表情',colour:'270',contents:[
      b('rs_say',{inputs:{TEXT:txt('你好呀')}}), b('rs_face'), b('rs_led'),
      b('rs_game'), b('rs_page')]},
    {kind:'category',name:'🦾 动起来',colour:'160',contents:[
      b('rs_sequence',{inputs:{SCALE:num(1)}}),
      b('rs_joint',{inputs:{ANGLE:num(120),MS:num(800)}}),
      b('rs_move',{inputs:{DIST:num(0.3)}}), b('rs_turn',{inputs:{DEG:num(90)}}),
      b('rs_wait',{inputs:{SEC:num(1)}})]},
    {kind:'category',name:'👁️ 看见',colour:'210',contents:[
      b('rs_sees',{inputs:{OBJ:txt('小猫')}})]},
    {kind:'category',name:'🔁 控制',colour:'120',contents:[
      b('controls_if'), b('controls_if',{extraState:{elseIfCount:0,hasElse:true}}),
      b('controls_repeat_ext',{inputs:{TIMES:num(3)}}),
      b('controls_whileUntil'),
      b('controls_for',{inputs:{FROM:num(1),TO:num(5),BY:num(1)}}),
      b('rs_forever'), b('controls_flow_statements')]},
    {kind:'category',name:'🔢 判断与计算',colour:'230',contents:[
      b('logic_compare'), b('logic_operation'), b('logic_negate'), b('logic_boolean'),
      b('math_number'), b('math_arithmetic'), b('math_modulo'),
      b('math_random_int',{inputs:{FROM:num(1),TO:num(10)}})]},
    {kind:'category',name:'✏️ 文字',colour:'160',contents:[b('text'), b('text_join')]},
    {kind:'category',name:'📦 变量',colour:'330',custom:'VARIABLE'},
  ]};
}

/* ══ 3. 画布 → RobotIR ══
   **这是这一页的全部意义**：Blockly 那边不执行任何东西，也不生成 JavaScript。
   生成 JS 再 eval 是这类项目最常见的做法，也是这里明确不做的 —— 那等于把
   "孩子拖出来的东西"和"能在这台机器上跑的东西"划等号。 */
function irFromWorkspace(ws, name){
  const top=ws.getTopBlocks(true).filter(b=>!b.outputConnection);
  const program=[];
  top.forEach(b=>{ let cur=b; while(cur){ const st=stmt(cur); if(st)program.push(st);
                                          cur=cur.getNextBlock(); } });
  return {version:META.ir_version||2, name:String(name||'未命名程序'), program};
}
function body(block,input){
  const out=[]; let cur=block.getInputTargetBlock(input);
  while(cur){ const st=stmt(cur); if(st)out.push(st); cur=cur.getNextBlock(); }
  return out;
}
function val(block,input,fallback){
  const t=block.getInputTargetBlock(input);
  return t?expr(t):fallback;
}
function stmt(b){
  const t=b.type;
  if(b.isShadow&&b.isShadow())return null;
  switch(t){
    case 'rs_say':      return {op:'say',   text:val(b,'TEXT','')};
    case 'rs_face':     return {op:'face',  name:b.getFieldValue('NAME')};
    case 'rs_led':      return {op:'led',   color:b.getFieldValue('COLOR')};
    case 'rs_wait':     return {op:'wait',  seconds:val(b,'SEC',1)};
    case 'rs_sequence': return {op:'sequence',name:b.getFieldValue('NAME'),
                                time_scale:val(b,'SCALE',1)};
    case 'rs_joint':    return {op:'joint', id:Number(b.getFieldValue('ID')),
                                angle:val(b,'ANGLE',120), time_ms:val(b,'MS',800)};
    case 'rs_move':     return {op:'move',  direction:b.getFieldValue('DIR'),
                                distance_m:val(b,'DIST',0.3)};
    case 'rs_turn':     return {op:'turn',  direction:b.getFieldValue('DIR'),
                                degrees:val(b,'DEG',90)};
    case 'rs_game':     return {op:'game',  name:b.getFieldValue('NAME')};
    case 'rs_page':     return {op:'page',  page:b.getFieldValue('PAGE')};
    case 'rs_forever':  return {op:'forever',body:body(b,'BODY')};
    case 'controls_repeat_ext': return {op:'repeat',times:val(b,'TIMES',1),body:body(b,'DO')};
    case 'controls_whileUntil':{
      const cond=val(b,'BOOL',false);
      return {op:'while',
              cond:b.getFieldValue('MODE')==='UNTIL'?{expr:'not',a:cond}:cond,
              body:body(b,'DO')};
    }
    case 'controls_for': return {op:'for',name:varName(b),
                                 from:val(b,'FROM',1),to:val(b,'TO',5),by:val(b,'BY',1),
                                 body:body(b,'DO')};
    case 'controls_flow_statements':
      /* Blockly 的 continue 我们没有对应语义 —— **不悄悄当成 break**，
         那会让程序行为和积木写的不一样。如实报错，让人改。 */
      if(b.getFieldValue('FLOW')!=='BREAK') throw new Error('暂时只支持「跳出循环」，还不支持「跳过这一次」');
      return {op:'break'};
    case 'controls_if':{
      /* else-if 展开成嵌套的 if/else —— IR 里只有二叉的 if，够用而且解释器简单 */
      const n=b.elseifCount_||0, hasElse=!!b.elseCount_;
      const build=(i)=>{
        if(i>n) return hasElse?body(b,'ELSE'):[];
        const alt=build(i+1);
        const node={op:'if', cond:val(b,i===0?'IF0':'IF'+i,false),
                    body:body(b,i===0?'DO0':'DO'+i)};
        /* 空的 else 干脆不写：语义完全一样，但会给存盘的程序和喂给模型的 JSON
           平白多一截噪音，来回转也就对不上了。 */
        if(alt.length) node.else=alt;
        return [node];
      };
      return build(0)[0];
    }
    case 'variables_set': return {op:'set',name:varName(b),value:val(b,'VALUE',0)};
    case 'math_change':   return {op:'change',name:varName(b),by:val(b,'DELTA',1)};
    default: throw new Error('还不认识这个积木：'+t);
  }
}
function varName(b){
  const f=b.getField('VAR');
  return String(f&&f.getText?f.getText():b.getFieldValue('VAR')||'x');
}
function expr(b){
  switch(b.type){
    case 'math_number':  return Number(b.getFieldValue('NUM'));
    case 'text':         return String(b.getFieldValue('TEXT'));
    case 'logic_boolean':return b.getFieldValue('BOOL')==='TRUE';
    case 'variables_get':return {expr:'var',name:varName(b)};
    case 'math_arithmetic':{
      const map={ADD:'+',MINUS:'-',MULTIPLY:'*',DIVIDE:'/',POWER:'^'};
      const op=map[b.getFieldValue('OP')];
      /* 兜底成加法是最坏的处理：程序照跑，算出来的东西不对，还没人报错。 */
      if(!op) throw new Error('不认识这个运算：'+b.getFieldValue('OP'));
      return {expr:'binop',op,a:val(b,'A',0),b:val(b,'B',0)};
    }
    case 'math_modulo':  return {expr:'binop',op:'%',
                                 a:val(b,'DIVIDEND',0),b:val(b,'DIVISOR',1)};
    case 'math_random_int': return {expr:'random',min:val(b,'FROM',1),max:val(b,'TO',10)};
    case 'logic_compare':{
      const map={EQ:'==',NEQ:'!=',LT:'<',LTE:'<=',GT:'>',GTE:'>='};
      return {expr:'compare',op:map[b.getFieldValue('OP')]||'==',
              a:val(b,'A',0),b:val(b,'B',0)};
    }
    case 'logic_operation': return {expr:'logic',
      op:b.getFieldValue('OP')==='OR'?'or':'and', a:val(b,'A',false),b:val(b,'B',false)};
    case 'logic_negate':    return {expr:'not',a:val(b,'BOOL',false)};
    case 'text_join':{
      const n=b.itemCount_||0, parts=[];
      for(let i=0;i<n;i++)parts.push(val(b,'ADD'+i,''));
      return {expr:'join',parts};
    }
    case 'rs_sees':         return {expr:'sees',object:val(b,'OBJ','')};
    default: throw new Error('还不认识这个值积木：'+b.type);
  }
}

/* ══ 4. RobotIR → 画布 ══
   AI 生成的、存过的程序都要能**摆回积木**，不然"AI 帮我改"就只是给你一段看不懂也
   改不了的 JSON。用 Blockly 的 JSON 序列化格式直接拼状态树。 */
function blockState(st){
  const S=(type,extra)=>({type,...(extra||{})});
  const chain=(list)=>{           /* 一串语句 → next 链 */
    const items=(list||[]).map(blockState).filter(Boolean);
    for(let i=0;i<items.length-1;i++) items[i].next={block:items[i+1]};
    return items[0]?{block:items[0]}:undefined;
  };
  const v=(x)=>({block:exprState(x)});
  switch(st.op){
    case 'say':      return S('rs_say',{inputs:{TEXT:v(st.text)}});
    case 'face':     return S('rs_face',{fields:{NAME:String(st.name||'happy')}});
    case 'led':      return S('rs_led',{fields:{COLOR:String(st.color||'#00e5ff')}});
    case 'wait':     return S('rs_wait',{inputs:{SEC:v(st.seconds??1)}});
    case 'sequence': return S('rs_sequence',{fields:{NAME:String(st.name||'')},
                                             inputs:{SCALE:v(st.time_scale??1)}});
    case 'joint':    return S('rs_joint',{fields:{ID:String(st.id??51)},
                       inputs:{ANGLE:v(st.angle??120),MS:v(st.time_ms??800)}});
    case 'move':     return S('rs_move',{fields:{DIR:String(st.direction||'forward')},
                                         inputs:{DIST:v(st.distance_m??0.3)}});
    case 'turn':     return S('rs_turn',{fields:{DIR:String(st.direction||'left')},
                                         inputs:{DEG:v(st.degrees??90)}});
    case 'game':     return S('rs_game',{fields:{NAME:String(st.name||'menu')}});
    case 'page':     return S('rs_page',{fields:{PAGE:String(st.page||'home')}});
    case 'forever':  return S('rs_forever',{inputs:{BODY:chain(st.body)}});
    case 'repeat':   return S('controls_repeat_ext',{inputs:{TIMES:v(st.times??1),DO:chain(st.body)}});
    case 'while':    return S('controls_whileUntil',{fields:{MODE:'WHILE'},
                       inputs:{BOOL:v(st.cond),DO:chain(st.body)}});
    case 'for':      return S('controls_for',{fields:{VAR:{name:String(st.name||'i')}},
                       inputs:{FROM:v(st.from??1),TO:v(st.to??5),BY:v(st.by??1),DO:chain(st.body)}});
    case 'break':    return S('controls_flow_statements',{fields:{FLOW:'BREAK'}});
    case 'set':      return S('variables_set',{fields:{VAR:{name:String(st.name||'x')}},
                                               inputs:{VALUE:v(st.value??0)}});
    case 'change':   return S('math_change',{fields:{VAR:{name:String(st.name||'x')}},
                                             inputs:{DELTA:v(st.by??1)}});
    case 'if':{
      const hasElse=(st.else||[]).length>0;
      return S('controls_if',{extraState:hasElse?{hasElse:true}:undefined,
        inputs:{IF0:v(st.cond),DO0:chain(st.body),
                ...(hasElse?{ELSE:chain(st.else)}:{})}});
    }
    case 'if_sees':  /* v1 老程序：等价于 if + 「看到…吗」 */
      return S('controls_if',{inputs:{IF0:{block:S('rs_sees',{inputs:{OBJ:v(st.object||'')}})},
                                      DO0:chain(st.body)}});
    default: return null;
  }
}
function exprState(x){
  const S=(type,extra)=>({type,...(extra||{})});
  if(x===null||x===undefined) return S('math_number',{fields:{NUM:0}});
  if(typeof x==='number') return S('math_number',{fields:{NUM:x}});
  if(typeof x==='boolean')return S('logic_boolean',{fields:{BOOL:x?'TRUE':'FALSE'}});
  if(typeof x==='string') return S('text',{fields:{TEXT:x}});
  const v=(y)=>({block:exprState(y)});
  switch(x.expr){
    case 'var':    return S('variables_get',{fields:{VAR:{name:String(x.name||'x')}}});
    case 'binop':{
      /* 取余在 Blockly 里是**另一个积木**（math_modulo），四则那个的下拉里没有。
         早先这里 `map[x.op]||'ADD'` 兜底，结果 `%` 悄悄变成了 `+` —— 摆回画布的
         程序和原来算的不是一回事，而且一声不吭。 */
      if(x.op==='%') return S('math_modulo',{inputs:{DIVIDEND:v(x.a),DIVISOR:v(x.b)}});
      const map={'+':'ADD','-':'MINUS','*':'MULTIPLY','/':'DIVIDE','^':'POWER'};
      return S('math_arithmetic',{fields:{OP:map[x.op]||'ADD'},inputs:{A:v(x.a),B:v(x.b)}}); }
    case 'compare':{ const map={'==':'EQ','!=':'NEQ','<':'LT','<=':'LTE','>':'GT','>=':'GTE'};
      return S('logic_compare',{fields:{OP:map[x.op]||'EQ'},inputs:{A:v(x.a),B:v(x.b)}}); }
    case 'logic':  return S('logic_operation',{fields:{OP:x.op==='or'?'OR':'AND'},
                                               inputs:{A:v(x.a),B:v(x.b)}});
    case 'not':    return S('logic_negate',{inputs:{BOOL:v(x.a)}});
    case 'random': return S('math_random_int',{inputs:{FROM:v(x.min??1),TO:v(x.max??10)}});
    case 'sees':   return S('rs_sees',{inputs:{OBJ:v(x.object||'')}});
    case 'join':{
      const parts=x.parts||[], inputs={};
      parts.forEach((p,i)=>inputs['ADD'+i]=v(p));
      return S('text_join',{extraState:{itemCount:parts.length},inputs});
    }
    default: return S('text',{fields:{TEXT:JSON.stringify(x)}});
  }
}
function loadIR(ws, doc){
  const blocks=(doc.program||[]).map(blockState).filter(Boolean);
  /* 顶层语句串成 next 链，整棵一次性交给 Blockly —— 一个个 append 会让它每插一个
     就重排一次，几十个积木下来慢得离谱。 */
  for(let i=0;i<blocks.length-1;i++) blocks[i].next={block:blocks[i+1]};
  const state={blocks:{languageVersion:0,blocks:blocks.length?[blocks[0]]:[]}};
  Blockly.serialization.workspaces.load(state, ws);
  return doc.name||'';
}


  return {setMeta, defineBlocks, toolbox, irFromWorkspace, loadIR,
          stmt, expr, blockState, exprState};
});
