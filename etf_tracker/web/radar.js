(() => {
  const root = $('#radar');
  // 旧进程也会从磁盘读取新版静态文件。
  if(location.port==='8765'){
    fetch('/api/events').then(r=>{
      if(r.status!==404)return;
      root.innerHTML='<div class="foot">此后台仍在运行旧版。<a href="http://127.0.0.1:8766/">打开新版预览</a>，或重启监控加载最新配置。</div>';
      $('#eventCard').parentElement.hidden=true;
      $('#eventCard').parentElement.style.display='none';
    }).catch(()=>{});
  }
  const group = g => esc(groupNames[g] || g);
  const multiple = w => w.ratio == null ? '—' : fmt(w.ratio,2)+'×';
  const signed = v => v == null ? '—' : '<span class="'+(v>0?'up':v<0?'down':'')+'">'+marketSigned(v)+'</span>';
  const table = (heads,rows) => '<div style="overflow:auto"><table><thead><tr>'+
    heads.map(h=>'<th>'+h+'</th>').join('')+'</tr></thead><tbody>'+rows.join('')+'</tbody></table></div>';
  const row = cells => '<tr>'+cells.map(c=>'<td>'+c+'</td>').join('')+'</tr>';
  let data, report, seq=0;
  const tone = x => x == null ? '#edf1f6' : x>=3 ? '#ad2940' : x>=2 ? '#dc624c' :
      x>=1.5 ? '#f5a767' : x>=1 ? '#fce1be' : x>=.7 ? '#c8dded' : '#86afcf';
  function draw(){
    if(!data?.rows?.length) return;
    const peak = Math.max(1,...data.rows.map(r=>Math.abs(r.net||0)));
    const width = Number($('#radarWidth').value);
    const stats = r=>r.windows[width];
    const sorted = [...data.rows].sort((a,b)=>(stats(b).ratio??-1)-(stats(a).ratio??-1));
    $('#radarStamp').textContent = data.day+' '+data.clock+' · '+sorted.reduce((a,b)=>a+b.size,0)+' 只';
    $('#radarRows').innerHTML = table(['指数','成交额 / 亿','覆盖','同窗倍数','≥2× / 可比','最少样本','当日主动买','估算净买 / 亿','方向覆盖','15 分钟量能分布　09:45 → 15:00'],
      sorted.map(r=>{
        const w=stats(r);
        const heat=r.heat.map((v,i)=>{
          const info=data.ticks[i]+' 截止 · '+multiple(v)+' · '+v.hot+'/'+v.count+' 只放量 · '+(v.covered?yi(v.amount)+' 亿':'缺数');
          return '<i tabindex="0" aria-label="'+info+'" title="'+info+'" style="background:'+tone(v.ratio)+'"></i>';
        }).join('');
        return row(['<button class="toGroup" data-g="'+esc(r.group)+'">'+group(r.group)+'</button>',
          w.covered?yi(w.amount):'—',w.covered+'/'+r.size,
          '<b style="color:'+(w.ratio>=2?'var(--up)':'var(--fg)')+'">'+multiple(w)+'</b>',
          w.hot+'/'+w.count,w.samples?w.samples+'日':'—',r.buy==null?'—':fmt(r.buy*100,1)+'%',
          '<div class="netHeat" style="background:linear-gradient(to right,'+(r.net>0?'#fae1e4':'#d9f0e7')+' '+Math.round(Math.abs(r.net||0)*100/peak)+'%,transparent 0)">'+signed(r.net==null?null:r.net/1e8)+'</div>',r.directions+'/'+r.size,'<div class="radarHeat">'+heat+'</div>']);
      }));
  }
  $('#radarWidth').onchange=draw;
  $('#radarRows').onclick=e=>{
    const g=e.target.closest('[data-g]')?.dataset.g;
    if(!g)return;
    $('#liveGroup').value=g;
    if(state)render();
    $('#flowBasket').value=g;
    loadFlowChart();
    if(report?.groups[g]){$('#eventGroup').value=g; drawEvents();}
    $('#rtTable').scrollIntoView({block:'center'});
  };
  function hint(e){
    if(e.target.title)$('#radarHint').textContent=e.target.title;
  }
  $('#radarRows').onmouseover=hint;
  $('#radarRows').onfocusin=hint;
  async function load(){
    const id=++seq;
    try {
      const d=await api('/api/radar?days='+$('#radarDays').value);
      if(id!==seq)return;
      data=d;
      if(!data.rows.length){$('#radarRows').textContent='等待有效分钟数据';return;}
      draw();
    }catch(e){
      if(id===seq)$('#radarStamp').textContent='更新失败 · 请检查后台版本及数据';
    }
  }
  $('#radarDays').onchange=load;
  async function futures(){
    try{
      const f=await api('/api/futures');
      $('#futureStamp').textContent=(f.day||'')+' · '+f.rows.length+'/4';
      $('#futureRows').innerHTML=f.rows.length?table(['连续','时点','期指','现货','基差 / 点','基差 %','持仓 / 手','较昨增减'],
        f.rows.map(x=>row([x.symbol,x.clock,fmt(x.price),fmt(x.spot),signed(x.points),signed(x.pct),
          x.oi.toLocaleString(),marketSigned(x.delta,0)]))):'暂无当日期现同步报价';
    }catch(e){$('#futureRows').textContent='期指接口暂不可用';}
  }
  function drawEvents(){
    const d=report.groups[$('#eventGroup').value];
    if(!d)return;
    $('#eventNote').textContent=d.size+' 只 · '+d.events.length+' 次同步放量'+(d.events.length<10?' · 小样本':'')+
      ' · 信号区间 '+report.start+' 至 '+report.end+' · IM 至 '+(report.last||'暂无');
    $('#eventStats').innerHTML=table(['观察期','有效样本','平均涨跌 %','中位数 %','上涨占比'],
      d.stats.map(s=>row([s.n+'日',s.count,signed(s.avg),signed(s.median),s.win==null?'—':fmt(s.win,1)+'%'])));
    $('#eventList').innerHTML=table(['日期','放量只数','中位倍数','1日 %','3日 %','5日 %','10日 %'],
      d.events.map(e=>row([e.day,e.hot,fmt(e.ratio)+'×',...[1,3,5,10].map(n=>signed(e.returns[n]))])));
  }
  $('#eventGroup').onchange=drawEvents;
  async function events(){
    try{
      report=await api('/api/events');
      const selector=$('#eventGroup');
      const last=selector.value||'KC50';
      selector.replaceChildren(...Object.keys(report.groups).map(g=>new Option(groupNames[g]||g,g)));
      if(report.groups[last])selector.value=last;
      drawEvents();
      const pool=report.review;
      $('#reviewLabel').textContent=pool?'候选观察池 · '+pool.day+' · '+pool.rows.length+' 只':'观察池等待更新';
      $('#reviewRows').innerHTML=(pool?.rows||[]).map(x=>'<span>'+esc(x.code)+'　'+esc(x.name)+'</span>').join('');
    }catch(e){$('#eventNote').textContent='事件数据暂不可用';}
  }
  load();futures();events();
  setInterval(load,60000);setInterval(futures,60000);setInterval(events,300000);
})();
