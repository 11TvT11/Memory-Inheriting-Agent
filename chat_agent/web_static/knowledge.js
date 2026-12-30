// 双层图谱只使用服务端的结构化投影，所有外部文本都按纯文本呈现。
window.mountKnowledge = ({currentId, sessionPath, request, closeDrawer, messageFor}) => {
  const el = id => document.getElementById(id);
  const dialog = el('knowledge'), map = el('kg-map'), detail = el('kg-detail');
  const selector = el('kg-task'), search = el('kg-search'), error = el('kg-error');
  const types = {decision:'决定',preference:'偏好',correction:'用户修订',file:'来源',fact:'事实',rule:'规则',conclusion:'结论'};
  const statuses = {confirmed:'已确认',pending:'待确认',denied:'已否定',stale:'已失效',stated:'用户陈述',observed:'已记录',recomputed:'已重算'};
  let data, session, selected, serial = 0;
  const nodes = () => [...data.knowledge, ...data.nodes];
  const text = (tag, value, host = detail) => {
    const item = document.createElement(tag);
    item.textContent = value;
    host.append(item);
    return item;
  };
  const button = (label, handler, host) => {
    const b = text('button', label, host);
    b.type = 'button';
    b.onclick = handler;
    return b;
  };
  function svg(tag, attrs, host = map, label = '') {
    const shape = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [key,value] of Object.entries(attrs)) shape.setAttribute(key, value);
    shape.textContent = label;
    host.append(shape);
    return shape;
  }

  async function load(action='view', task=data?.task, row=null, value='', parent=null) {
    const seq = ++serial;
    if (!session || currentId()!==session) {
      error.textContent = '请先选择会话，再打开图谱。';
      return;
    }
    error.textContent = '正在读取…';
    const json = {action,task,id:row?.id || '',text:value,revision:row?.revision,version:row?.revision};
    if(parent) Object.assign(json,{parent:parent.id,parent_revision:parent.revision});
    if (row?.id.startsWith('t:')) json.revision = row.review || 0;
    try {
      const next = await request(sessionPath(session)+'/knowledge', {json});
      if (seq!==serial || session!==currentId() || !dialog.open) return;
      data = next;
      selector.replaceChildren();
      for (const task of data.tasks) {
        const option = text('option', (task.turn ? '第 '+task.turn+' 轮 · ' : '') + task.title, selector);
        option.value = task.id;
      }
      if (!data.tasks.length) text('option','暂无执行记录',selector);
      selector.disabled = !data.tasks.length;
      if (data.task) selector.value=data.task;
      error.textContent = '';
      if (action==='add') selected=data.knowledge.at(-1)?.id;
      if (!nodes().some(n=>n.id===selected)) {
        selected = data.knowledge.find(r=>r.task===data.task)?.id || nodes()[0]?.id;
      }
      draw(true);
    } catch (e) {
      if (seq===serial) error.textContent = messageFor(e,'更新失败，请刷新图谱。');
    }
  }

  function choose(row) {
    selected = row.id;
    if (row.task && row.task!==data.task) {
      void load('view',row.task);
      return;
    }
    draw(true);
  }

  function edit(row, parent=null) {
    detail.replaceChildren();
    text('h3',row?'修订知识':parent?'添加推导结论':'新增长期知识');
    if(parent) text('p','依据 · '+parent.text);
    text('p',row?.id.startsWith('t:')?'保留字段格式可自动重算。无法从新依据推导的下游结论将移除。':'保存即确认。下一次回答相关问题时可使用。');
    const field = text('textarea','');
    field.value=row?.text || '';
    field.maxLength=220;
    field.setAttribute('aria-label','知识内容');
    button('保存并确认',()=>void load(row?'edit':'add',data.task,row,field.value,parent)).className='kg-primary';
    button('取消',()=>draw());
    field.focus();
  }

  function inspect(row, edges, lookup) {
    detail.replaceChildren();
    if (!row) {
      text('h3','查看依据');
      text('p','点选节点可定位上下游，确认、修订或否定知识。');
      return;
    }
    const long = row.id.startsWith('m:');
    text('small',(long?'长期认知':'任务图谱')+'  /  '+statuses[row.status]);
    text('small',long ? '当前版本 v'+row.revision :
      '来源 v'+row.source_version+' · 修订 '+(row.review||0)+' · 依赖版本 '+row.revision.slice(0,8));
    text('h3',types[row.kind]+(row.turn?' · 第 '+row.turn+' 轮':''));
    text('p',row.text).className='kg-body';
    if (row.status!=='stale') {
      if (row.status!=='confirmed') button('确认',()=>void load('confirm',data.task,row)).className='kg-primary';
      button('修改',()=>edit(row));
      if (row.status!=='denied') button('否定',()=>void load('deny',data.task,row)).className='kg-deny';
      if (long && ['confirmed','stated'].includes(row.status)) button('基于此推导',()=>edit(null,row));
    }
    if (row.status==='pending') text('p','候选内容尚未参与长期召回。');
    if (!long) text('p','确认用于核对来源。修改会重算下游结论。否定会移除依赖它的结论。');
    const related = new Set();
    for (const [from,to] of edges) {
      if (from===row.id) related.add(to);
      if (to===row.id) related.add(from);
    }
    if (related.size) {
      text('h4','关联节点 · '+related.size);
      for (const id of related) {
        const other=lookup.get(id);
        button(other.text.slice(0,36),()=>choose(other)).className='kg-link';
      }
    }
    if (row.refs.length) {
      text('h4','证据引用 · '+row.refs.length);
      for (const ref of row.refs) text('code',ref);
    }
  }

  function draw(focus=false) {
    const lookup = new Map(nodes().map(n=>[n.id,n]));
    const edges = [];
    for (const n of lookup.values()) {
      for (const id of n.parents) if (lookup.has(id)) edges.push([id,n.id,false]);
      for (const id of n.links || []) if (lookup.has(id)) edges.push([id,n.id,true]);
    }
    const query = search.value.trim().toLowerCase();
    const matches = n=>[n.text,...n.refs].join(' ').toLowerCase().includes(query);
    const visible = nodes().filter(matches);
    if (query && !visible.some(n=>n.id===selected)) selected=visible[0]?.id;
    const cols = [[],[],[],[]];
    for (const n of lookup.values()) {
      const column = n.id.startsWith('m:')?0:n.kind==='conclusion'?1:n.kind==='file'||n.kind==='rule'?3:2;
      cols[column].push(n);
    }
    el('kg-long').textContent='长期认知 · '+cols[0].length;
    el('kg-short').textContent='任务图谱 · '+data.nodes.length;
    map.replaceChildren();
    el('kg-empty').hidden=!!visible.length;
    el('kg-empty').textContent=query?'没有匹配的节点':'当前还没有知识，点击「记一条」添加决定或偏好。';
    map.toggleAttribute('hidden',!visible.length);
    const pos = new Map();
    const width = 790, height = Math.max(315,...cols.map(c=>c.length*88+32));
    map.setAttribute('width',width);
    map.setAttribute('height',height);
    cols.forEach((col,i)=>col.forEach((n,j)=>{
      pos.set(n.id,[13+i*197,22+j*88]);
    }));
    svg('path',{d:'M201 0V'+height, class:'kg-divider'});
    for (const [a,b,cross] of edges) {
      const [x,y]=pos.get(a), [u,v]=pos.get(b);
      const same=x===u, start=x+(x>u?0:164), end=u+(x<u||same?0:164);
      const mid=same?start+25:(start+end)/2;
      const active=selected===a||selected===b;
      svg('path',{d:'M'+start+' '+(y+30)+' C'+mid+' '+(y+30)+' '+mid+' '+(v+30)+' '+end+' '+(v+30),
        class:'kg-edge'+(active?' active':'')+(cross?' cross':'')});
      if(active) svg('circle',{cx:end,cy:v+30,r:4,fill:'#337b65'});
    }
    let target;
    for (const n of lookup.values()) {
      const [x,y]=pos.get(n.id);
      const g=svg('g',{transform:'translate('+x+' '+y+')',tabindex:0,role:'button','aria-label':n.text,
        class:'kg-node '+(n.id.startsWith('m:')?'long':n.kind)+(n.id===selected?' selected':'')+
          (['denied','stale'].includes(n.status)?' off':'')+(!matches(n)?' faded':'')});
      svg('title',{},g,n.text);
      svg('rect',{width:164,height:62,rx:9},g);
      svg('text',{x:10,y:19,class:'kg-status'},g,types[n.kind]+' · '+statuses[n.status]);
      svg('text',{x:10,y:43},g,n.text.slice(0,10)+(n.text.length>10?'…':''));
      g.onclick=()=>choose(n);
      g.onkeydown=e=>{if(['Enter',' '].includes(e.key)){e.preventDefault();choose(n);}};
      if (n.id===selected) target=g;
    }
    inspect(lookup.get(selected),edges,lookup);
    if(focus && target) target.scrollIntoView({block:'nearest',inline:'nearest'});
  }

  el('knowledge-open').onclick=()=>{
    closeDrawer(false);
    session=currentId();
    data=null;
    selected=null;
    search.value='';
    selector.replaceChildren();
    map.replaceChildren();
    detail.replaceChildren();
    dialog.showModal();
    void load();
  };
  el('kg-close').onclick=()=>dialog.close();
  el('kg-reload').onclick=()=>void load();
  el('kg-add').onclick=()=>{if(data) edit(null);};
  selector.onchange=()=>{selected=null;void load('view',selector.value);};
  search.oninput=()=>{if(data) draw(true);};
};
