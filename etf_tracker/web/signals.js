(() => {
  let report;
  const picker = $('#signalGroup');
  const name = g => esc(groupNames[g] || g);
  const pct = v => v == null ? '—' : fmt(v,1)+'%';
  const signed = v => v==null?'—':'<span class="'+(v>0?'up':v<0?'down':'')+'">'+marketSigned(v)+'</span>';
  const ratio = (k,n) => n ? k+'/'+n+' · '+pct(k*100/n) : '—';
  const tr = cells => '<tr>'+cells.map(x=>'<td>'+x+'</td>').join('')+'</tr>';
  function table(id,heads,rows){
    $(id).innerHTML='<table><thead><tr>'+heads.map(x=>'<th>'+x+'</th>').join('')+'</tr></thead><tbody>'+
      rows.map(tr).join('')+'</tbody></table>';
  }
  function draw(){
    if(!report)return;
    const g=report.groups[picker.value];
    if(!g)return;
    const current=g.history[0]?.day===report.day?g.history[0]:null;
    $('#signalDate').textContent=report.day+' 收盘 · '+g.size+' 只 · '+g.valid+' 个可比日';
    $('#signalInfo').textContent='有效样本始于 '+(g.first||'—')+'，最近 250 个交易日中排除 '+g.missing+
      ' 天（含上市前、基准不足或缺行情）。IM 连续截至 '+(report.im||'—')+'。计算于 '+report.created+'。';
    const parts=['放量强度','同步范围','市场跌幅','收盘位置'], limits=[35,30,20,15];
    $('#signalSummary').innerHTML=current?
      '<div class="signalMain"><strong>'+fmt(current.score,1)+'</strong> / 100　'+esc(current.kind)+
      '<div>'+current.hot+'/'+g.size+' 只放量 · 中位 '+fmt(current.ratio,2)+'×</div></div>'+
      current.parts.map((v,i)=>'<div>'+parts[i]+'　<b>'+fmt(v,1)+'</b> / '+limits[i]+
        '<div class="scoreTrack"><div style="width:'+(v/limits[i]*100)+'%"></div></div></div>').join('')+
      '<div>当日估算净申购<div><b>'+(current.flow==null?'待补齐':signed(current.flow)+' 亿')+'</b></div></div>'
      :'当日行情或历史基准不齐，暂不评分。';
    const n=$('#signalHorizon').value;
    const mode=$('#signalMode').value;
    const stats=Object.entries(g[mode]);
    table('#signalStats',[mode==='stats'?'形态':'得分','天数','净申购 / 可验证','申赎中位数 / 亿','连续净申购 3 日','IM '+n+' 日均涨跌 %','IM 上涨占比','收益样本'],
      stats.map(([k,x])=>{
        const r=x.returns[n];
        return [esc(k),x.count,ratio(x.positive,x.verified),signed(x.median_flow),x.eligible?x.streaks+'/'+x.eligible:'—',
          signed(r.avg),pct(r.win),r.count+(r.count>0&&r.count<10?' · 小样本':'')];
      }));
    const events=g.history.filter(x=>x.unusual);
    $('#signalCount').textContent='逐次核对 · '+events.length+' 次同步放量';
    table('#signalHistory',['日期','形态','得分','放量只数','中位倍数','沪深300 %','净申购 / 亿','连申 3 日','IM '+n+' 日 %'],
      events.map(x=>[x.day,esc(x.kind),fmt(x.score,1),x.hot+'/'+g.size,fmt(x.ratio,2)+'×',signed(x.market),
        signed(x.flow),x.streak==null?'—':x.streak?'是':'否',signed(x.returns[n])]));
    $('#signalRanks').innerHTML=Object.entries(report.groups)
      .map(([key,o])=>[key,o.history[0]?.day===report.day?o.history[0].score:null])
      .sort((a,b)=>(b[1]??-1)-(a[1]??-1))
      .map(([key,v])=>'<button aria-pressed="'+(key===picker.value)+'" data-key="'+esc(key)+'">'+name(key)+' '+(v==null?'—':fmt(v,1))+'</button>').join('');
  }
  function choose(key){
    if(!report?.groups[key])return;
    picker.value=key;
    draw();
  }
  $('#signalRanks').onclick=e=>choose(e.target.dataset.key);
  $('#radarRows').addEventListener('click',e=>choose(e.target.closest('[data-g]')?.dataset.g));
  picker.onchange=$('#signalMode').onchange=$('#signalHorizon').onchange=draw;
  async function load(){
    try{
      let response=await fetch('/api/closing-signals');
      if(response.status===404)response=await fetch('/closing-signals.json',{cache:'no-store'});
      if(!response.ok)throw Error();
      const next=await response.json();
      if(!Object.keys(next.groups).length)throw Error();
      report=next;
      const last=picker.value||'KC50';
      picker.replaceChildren(...Object.keys(report.groups).map(g=>new Option(groupNames[g]||g,g)));
      if(report.groups[last])picker.value=last;
      draw();
    }catch(e){
      $('#signalDate').textContent='收盘评分暂不可用，请检查本地数据';
      $('#signalSummary').replaceChildren();
      $('#signalStats').replaceChildren();
      $('#signalHistory').replaceChildren();
      $('#signalRanks').replaceChildren();
      report=null;
    }
  }
  load();
  setInterval(load,300000);
})();
