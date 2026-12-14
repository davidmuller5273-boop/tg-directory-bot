/* 走势连线：把每期开出的球和下一期的球用海蓝色细线连起来（同一组内各连各的：号码分布 / 大小 / 单双）。
   组的起点由渲染时在该组第一列的格子上加 data-gs 标出；没有标记的表只有一组。 */
function trendLine(wrapId,tableId){
  var w=document.getElementById(wrapId),t=document.getElementById(tableId);if(!w||!t)return;
  var svg=w.querySelector("svg.tline");
  if(!svg){
    svg=document.createElementNS("http://www.w3.org/2000/svg","svg");svg.setAttribute("class","tline");svg.setAttribute("aria-hidden","true");
    w.insertBefore(svg,w.firstChild);
    if(window.ResizeObserver){new ResizeObserver(function(){trendLine(wrapId,tableId)}).observe(t)}
  }
  var lines={},order=[],body=t.tBodies[0];
  if(body&&t.offsetParent!==null){
    var sr=svg.getBoundingClientRect(),ox=sr.left,oy=sr.top;   /* svg 跟着表格内容一起滚动，以它自己的左上角为原点 */
    for(var r=0;r<body.rows.length;r++){
      var cells=body.rows[r].cells,grp=-1,marked=false;
      for(var i=0;i<cells.length;i++){
        if(cells[i].hasAttribute("data-gs")){grp++;marked=true}
        var ball=cells[i].querySelector("i.cb");
        if(!ball)continue;
        var g=marked?grp:0,q=ball.getBoundingClientRect();
        if(!lines[g]){lines[g]=[];order.push(g)}
        lines[g].push((q.left+q.width/2-ox).toFixed(1)+","+(q.top+q.height/2-oy).toFixed(1));
      }
    }
  }
  svg.setAttribute("width",Math.max(t.offsetWidth,w.clientWidth));svg.setAttribute("height",t.offsetHeight);
  svg.innerHTML=order.map(function(g){return lines[g].length<2?"":'<polyline points="'+lines[g].join(" ")+'"/>'}).join("");
}
window.addEventListener("resize",function(){document.querySelectorAll(".chartwrap").forEach(function(w){var t=w.querySelector("table");if(t)trendLine(w.id,t.id)})});
