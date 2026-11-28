"use strict";
// Only distance to the representative is encoded. Angle separates portraits.
function pack(group) {
    const center={id:group.rep,d:0,x:0,y:0,size:76};
    const rest=group.items.map((id,i)=>({id,d:group.distances[i]})).filter(p=>p.id!==group.rep)
        .sort((a,b)=>a.d-b.d||(a.id<b.id?-1:1));
    if(!rest.length)return {side:84,points:[center]};
    const far=rest[rest.length-1].d, golden=Math.PI*(3-Math.sqrt(5));
    const count=rest.length;
    for(let first=0;first<count;){
        let end=first+1;
        while(end<count&&rest[end].d===rest[first].d)end++;
        const ratio=far?rest[first].d/far:0;
        const radius=70+Math.sqrt(count)*24*(.65*ratio+.35*Math.sqrt(first/count));
        for(let i=first;i<end;i++){
            const p=rest[i],angle=first*golden+2*Math.PI*(i-first)/(end-first);
            p.size=56-26*ratio;p.x=radius*Math.cos(angle);p.y=radius*Math.sin(angle);
        }
        first=end;
    }
    const points=[center].concat(rest);
    // Expand all radii together to preserve ordering; equal distances stay on one ring.
    function fits(scale){
        const cells=new Map(),cell=84;
        for(const p of points){
            const cx=Math.floor(scale*p.x/cell),cy=Math.floor(scale*p.y/cell);
            for(let a=cx-1;a<=cx+1;a++)for(let b=cy-1;b<=cy+1;b++){
                for(const q of (cells.get(a+","+b)||[])){
                    if(scale*Math.hypot(p.x-q.x,p.y-q.y)<(p.size+q.size)/2+4)return false;
                }
            }
            const key=cx+","+cy;
            if(!cells.has(key))cells.set(key,[]);
            cells.get(key).push(p);
        }
        return true;
    }
    let scale=1;
    while(!fits(scale))scale*=1.22;
    let extent=0;
    for(const p of points){
        p.x*=scale;p.y*=scale;
        extent=Math.max(extent,Math.abs(p.x)+p.size/2,Math.abs(p.y)+p.size/2);
    }
    return {side:Math.ceil(2*extent)+8,points};
}
module.exports={pack};
