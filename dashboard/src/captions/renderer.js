// The dashboard and the offline export page load the same Canvas renderer.
window.OpenShortsCaptions = (() => {
  const presets = {
    neon_noir: {label: 'Neon Noir', color: '#00FAFF'},
    tape_cut: {label: 'Tape Cut', color: '#E1FF27'},
    lumiere: {label: 'Lumière', color: '#FFCE77'},
    orbit_chrome: {label: 'Orbit Chrome', color: '#477AFF'},
    redline: {label: 'Redline', color: '#FF6114'},
    candy_pop: {label: 'Candy Pop', color: '#FF72B1'}
  };
  const fonts = ['900 100px Outfit', '700 100px Outfit', '500 100px Outfit',
    '100px Yellowtail', '900 100px "Barlow Condensed"', 'italic 800 100px "Playfair Display"',
    '100px Anton', '100px "Lilita One"'];
  const ready = () => Promise.all(fonts.map(f => document.fonts.load(f)));
  // Preserve the original gradients exactly until the user picks a colour.
  let accent, ringEnabled, heartEnabled, streaksEnabled, calm, visible, extraWidth;
  function tint(original, amount=0) {
    if(!accent) return original;
    const target=amount<0?0:255;
    const rgb=accent.map(value=>Math.round(value+(target-value)*Math.abs(amount)));
    return 'rgb('+rgb.join(',')+')';
  }
  const clamp = x => Math.max(0, Math.min(1, x));
  const ease = x => 1 - (1 - clamp(x)) ** 3;
  const pop = t => 1 + 2.6 * (clamp(t)-1)**3 + 1.6 * (clamp(t)-1)**2;
  const cap = s => s.toLocaleUpperCase('de');
  let c, scale;

  // Fit the painted bounds (including swashes), leaving room for the outline.
  function type(text, font, maxW, maxH, tracking=0) {
    c.font=font;
    c.letterSpacing=tracking+'px';
    const m=c.measureText(text);
    const l=m.actualBoundingBoxLeft, r=m.actualBoundingBoxRight;
    const a=m.actualBoundingBoxAscent, d=m.actualBoundingBoxDescent;
    // Keep a stable cap height even on short lowercase lines. A wide video
    // can take longer phrases before any compression is needed.
    const height=Math.max(a+d,c.measureText('H').actualBoundingBoxAscent,1);
    const sx=Math.min((maxW+extraWidth)/(r+l||1),maxH/height);
    const k=Math.min(maxH/height,sx*1.14);
    const {count,focus}=visible.shift();
    const words=text.split(' ');
    text=words.slice(0,count).join(' ');
    const x=(l-r)*sx/2;
    const right=x+c.measureText(text).actualBoundingBoxRight*sx;
    const boundary=i=>x+c.measureText(words.slice(0,i).join(' ')).width*sx+c.measureText(' ').width*sx/2;
    let span=null;
    if(focus==='line' || (focus>=0 && focus<count)){
      span=[focus==='line' || !focus ? -1000 : boundary(focus),
        focus==='line' || focus===words.length-1 ? 1000 : boundary(focus+1)];
    }
    const prefix=focus>0 ? words.slice(0,focus).join(' ')+' ' : '';
    const startX=x+c.measureText(prefix).width*sx;
    return {text,font,tracking,k,sx,right,span,startX,focus,w:(r+l)*sx,h:(a+d)*k,x,y:(a-d)*k/2};
  }
  function ink(f, fill, stroke=null, border=0, dx=0, dy=0) {
    if (!f.text) return;
    c.save();
    c.font=f.font;
    c.letterSpacing=f.tracking+'px';
    c.translate(f.x+dx,f.y+dy);
    c.scale(f.sx,f.k);
    if(stroke && border>0){
      c.strokeStyle=stroke;
      c.lineWidth=border/f.k;
      c.strokeText(f.text,0,0);
    }
    if(fill){c.fillStyle=fill; c.fillText(f.text,0,0);}
    c.restore();
  }
  // Clip the coloured pass between words. Both passes use the full line's
  // metrics so the highlighted word does not move when its colour changes.
  function highlight(f,paint){
    if(!f.span || !f.text)return;
    c.save();
    c.beginPath(); c.rect(f.span[0],-400,f.span[1]-f.span[0],800); c.clip();
    paint();
    c.restore();
  }
  function wordInk(f,colour,base,stroke=null,border=0,dy=0){
    ink(f,base,stroke,border,0,dy);
    if(f.span){
      c.save(); clear();
      highlight(f,()=>ink(f,colour,null,0,0,dy));
      c.restore();
    }
  }
  function gradient(f, stops, horizontal=false) {
    const g=horizontal
      ? c.createLinearGradient((-f.w*.5-f.x)/f.sx,0,(f.w*.5-f.x)/f.sx,0)
      : c.createLinearGradient(0,(-f.h*.5-f.y)/f.k,0,(f.h*.5-f.y)/f.k);
    for(const [at,col] of stops)g.addColorStop(at,col);
    return g;
  }
  function cast(col, blur, y=0, x=0){
    c.shadowColor=col; c.shadowBlur=blur*scale;
    c.shadowOffsetY=y*scale; c.shadowOffsetX=x*scale;
  }
  function clear(){cast('transparent',0);}
  function path(d,fill,outline,width=1) {
    const p=new Path2D(d);
    if(fill){c.fillStyle=fill; c.fill(p);}
    if(outline){c.strokeStyle=outline; c.lineWidth=width; c.stroke(p);}
  }
  function star(x,y,r,fill,turn=0,stroke=null,width=0){
    c.save(); c.translate(x,y); c.rotate(turn); c.scale(r*.78,r);
    path('M0 -1 C.1 -.25 .2 -.12 1 0 C.2 .12 .1 .25 0 1 C-.1 .25 -.2 .12 -1 0 C-.2 -.12 -.1 -.25 0 -1Z',fill,stroke,width/r);
    c.restore();
  }
  function oval(w,h,color,y=0) {
    c.save(); c.translate(0,y); c.scale(w,h);
    const g=c.createRadialGradient(0,0,.12,0,0,1);
    g.addColorStop(0,color);g.addColorStop(1,'transparent');
    c.fillStyle=g; c.fillRect(-1,-1,2,2);c.restore();
  }

  function neon(a,b,t,light){
    const base=type(cap(a),fonts[0],550,79,1.3);
    const tube=type(b,fonts[3],642,176);
    const pulse=clamp((t-.52)/.36);
    const lit=ease(pulse);
    const w=tube.w*.5;
    c.save();
    c.translate(0,6+15*(1-ease(t/.18)));
    if(light) oval(433,229,'#02091bb5',0);
    c.save();
    c.translate(0,-tube.h*.47-54);
    cast('#07081d',13,5);
    wordInk(base,tint('#61fcff'),'#fff','#070919',12);
    c.restore();
    c.save();
    c.rotate(-.061);
    c.translate(0,base.h*.44);
    // A deep blue collar isolates the teal light from both skin and sky.
    cast('#040622',28,8);
    ink(tube,'#060a21','#060a21',36);
    clear();
    ink(tube,'#ffffff');
    // Draw the lit word separately so neither a swash nor its glow is
    // cut off by a rectangular word mask.
    if(tube.span && tube.text){
      const litWord={...tube,x:tube.startX,
        text:tube.focus==='line' ? tube.text : tube.text.split(' ')[tube.focus]};
      c.globalAlpha *= .23+.77*lit;
      for(const [blur,col] of [[85,tint('#008aff',-0.35)],[47,tint('#00dcff',-0.12)],[20,tint('#00ffff',0)]]){
        cast(col,blur);
        ink(litWord,tint('#00cfe3',-0.14),tint('#00e6ff',0),12);
      }
      clear();
      ink(litWord,tint('#00334d',-0.8),tint('#00304a',-0.8),17);
      cast(tint('#04faff',0),10);
      ink(litWord,'#eaffff',tint('#00faff',0),8);
      clear();
      ink(litWord,gradient(tube,[[0,tint('#9bfffc',0.46)],[.46,'#fff'],[1,tint('#abfffa',0.48)]]),tint('#c6ffff',0.7),1.8);
    }
    c.restore();
    // A hand-drawn hot pink reflection with a moving glint at its tip.
    const u=ease((t-.62)/.48);
    if(u>0 && tube.text){
      c.save();
      const ww=Math.min(323,w*.94+15);
      c.translate(-6,tube.h*.5+63);
      c.rotate(-.055);
      c.beginPath(); c.rect(-ww-50,-78,(2*ww+50)*u+15,180); c.clip();
      const d='M '+(-ww)+' 17 Q '+(-ww*.15)+' -22 '+ww+' -4 Q '+(ww*.58)+' -1 '+(ww*.31)+' 17';
      cast('#090229',13);
      path(d,null,'#310d32',18);
      cast('#ff0090',38); path(d,null,'#ff1688',13);
      cast('#ff0090',13); path(d,null,'#ff309b',11);
      clear(); path(d,null,'#ffe9fb',4);
      c.restore();
      c.save();cast('#89ffff',14);
      star(w*.95-9,-tube.h*.5+15,26+10*Math.sin(5*t),'#faffff',.1);
      if(u<1)star(ww*(u*2-1),tube.h*.5+63,32,'#fff');
      c.restore();
    }
    c.restore();
  }

  // Seed the paper fibres once so the texture stays glued to the strip.
  const pulp=document.createElement('canvas');
  pulp.width=800; pulp.height=205;
  const fibre=pulp.getContext('2d');
  let seed=127;
  function rand(){seed=(Math.imul(seed,1664525)+1013904223)>>>0;return seed/4294967296;}
  for(let i=0;i<14300;i++){
    fibre.fillStyle=rand()>.42?'#0c090519':'#ffffff41';
    fibre.fillRect(rand()*800,rand()*205,rand()*3.2+.65,rand()*1.7+.3);
  }
  function rip(w,h){
    const p=new Path2D();
    p.moveTo(-w,-h);
    for(let i=-w;i<w;i+=8)p.lineTo(i,-h-rand()*3);
    for(let i=-h;i<h;i+=5)p.lineTo(w+rand()*12+i*.07,i);
    for(let i=w;i>-w;i-=8)p.lineTo(i,h+rand()*4);
    for(let i=h;i>-h;i-=4)p.lineTo(-w-rand()*11+i*.08,i);
    p.closePath();
    return p;
  }
  function tape(a,b,t){
    const first=type(cap(a),fonts[4],561,104,-1.7);
    const second=type(cap(b),fonts[4],620,123,-1.7);
    function strip(f,y,x,turn,p,offset){
      if (!f.text) return;
      const w=f.w/2+26, h=f.h/2+16;
      seed=offset+27;
      c.save();
      c.translate(x,y);
      c.rotate(turn);
      c.translate((1-p)*(x<0?-42:52),0);
      if(p<1){c.beginPath(); c.rect(-w-60,-200,p*(2*w+120),400); c.clip();}
      const paper=rip(w,h);
      cast('#0b0705b8',15,10,2);
      c.fillStyle='#fffaf0'; c.fill(paper);
      clear();
      const dark=accent && (accent[0]*.299+accent[1]*.587+accent[2]*.114)<130;
      ink(f,'#141311');
      highlight(f,()=>{
        c.fillStyle=tint('#e1ff27'); c.fill(paper);
        ink(f,dark?'#ffffff':'#141311');
      });
      c.clip(paper);
      c.drawImage(pulp,-400+offset-extraWidth/2,-103,800+extraWidth,205);
      c.restore();
    }
    strip(first,-second.h/2-13,-34,-.058,ease(t/.18),1);
    strip(second,first.h/2+14,21,.032,ease((t-.45)/.2),16);
    c.save();
    c.translate(first.w*.5-10,-second.h/2-56);
    if (!first.text) c.globalAlpha=0;
    c.scale(pop((t-.68)/.25),pop((t-.68)/.25));
    cast('#1005035c',6,3);
    path('M-3 -17 Q-1 -39 7 -57 M17 -8 Q35 -33 57 -43 M27 13 L64 6',null,'#ff4a26',14);
    c.restore();
    const u=ease((t-.68)/.33);
    if(u>0){
      c.save(); c.translate(33,first.h*.5+second.h*.5+22);
      c.scale(second.w/600,1);
      c.beginPath(); c.rect(-320,-70,650*u,150); c.clip();
      path('M-302 10 Q-100 -15 292 8 Q112 8 -252 32 L-223 23 Z','#ff4825');
      c.restore();
    }
  }

  function gold(a,b,t,light){
    const top=type(cap(a),fonts[1],608,62,11);
    const word=type(b,fonts[5],683,159,-2.3);
    const u=ease((t-.37)/.48), sh=clamp((t-.56)/1.44);
    c.save();
    c.translate(0,5);
    if(!light)oval(440,237,'#150c0b9e');
    c.save();
    c.translate(0,-word.h/2-54);
    cast(light?'#fff8edcc':'#0d0401',10,3);
    wordInk(top,tint('#ffce77'),light?'#241912':'#fffaf0',light?'#fff9ef61':'#311d14',light?2:6);
    c.restore();
    c.save();
    c.translate(0,word.h*.1+18*(1-u));
    cast(light?'#fff7e2bb':'#1f0907',15,5);
    ink(word,light?'#281608':'#fffaf0',light?'#ffebc477':'#311a0f',light?3:9);
    clear();
    const metal=light?[[0,'#21160f'],[.5,'#623510'],[.54,'#422105'],[1,'#211307']]:
      [[0,tint('#fff8dc',0.68)],[.42,tint('#ffde8a',0.2)],[.59,tint('#ffefbf',0.52)],[1,tint('#ffbd54',-0.1)]];
    highlight(word,()=>ink(word,gradient(word,metal)));
    if(sh>0&&sh<1) {
      const col=light?'rgba(181,104,27,.68)':'#fffde5';
      const center=.12+.76*sh;
      ink(word,gradient(word,[[center-.12,'transparent'],[center,col],[center+.12,'transparent']],true));
    }
    c.restore();
    const h=word.h*.61+43;
    c.translate(0,h);
    const col=light?'#683b0d':tint('#ffda88',0.12);
    cast(light?'#fff7e5':'#1a0d04',7);
    for(const side of [-1,1]){
      c.save(); c.scale(side*u,1);
      path('M25 0 Q98 -2 202 0 Q103 3 25 0',col,col,1.6);
      c.restore();
    }
    star(0,0,15+6*u,col);
    c.restore();
  }

  function orbit(a,b,t){
    const first=type(a,fonts[0],550,91,-2);
    const second=type(cap(b),fonts[4],628,153,3.8);
    const rise=ease((t-.3)/.32);
    const radius=second.w*.5+45;
    const height=second.h*.5+46;
    const arc=clamp((t-.27)/.78);
    const tilt=-.146;
    const turn=Math.PI*(.97-.90*ease((t-.49)/1.31));
    const navy='#070d2c';

    c.save();
    c.translate(0,first.h/2+12);
    const ring=c.createLinearGradient(-radius,0,radius,0);
    ring.addColorStop(0,tint('#a182ff',0.28));
    ring.addColorStop(.4,tint('#e1faff',0.7));
    ring.addColorStop(.75,tint('#68eaff',0.35));
    ring.addColorStop(1,tint('#2ba3ff',0));
    function trail(start,end){
      if(!ringEnabled || end<=start)return;
      c.save();
      c.rotate(tilt);
      c.beginPath(); c.ellipse(0,0,radius,height,0,start,end);
      cast(tint('#2033ff',-0.25),16);
      c.lineWidth=10; c.strokeStyle=tint('#2035d4',-0.31); c.stroke();
      cast(tint('#319aff',0),9);
      c.lineWidth=6; c.strokeStyle=ring; c.stroke();
      clear(); c.lineWidth=2; c.strokeStyle='white'; c.stroke();
      c.restore();
    }
    trail(Math.PI,Math.PI+arc*Math.PI);
    c.save();
    c.translate(0,-(first.h+second.h)/2-46+14*(1-ease(t/.18)));
    c.transform(1,0,-.106,1,0,0);
    cast('#03041f',15,6);
    wordInk(first,tint('#87bcff',.32),'#ffffff',navy,14);
    c.restore();
    c.save();
    c.translate(0,17*(1-rise));
    c.transform(1,0,-.115,1,0,0);
    const metal=gradient(second,[
      [0,'#ffffff'],[.13,tint('#c6f6ff',0.66)],[.36,tint('#87bcff',0.32)],[.46,tint('#477aff',0)],
      [.5,tint('#3253c7',-0.28)],[.527,tint('#eefaff',0.92)],[.64,'#ffffff'],[.83,tint('#d7eaff',0.78)],[1,tint('#81aaff',0.3)]
    ]);
    cast('#030621bd',16,10);
    ink(second,navy,navy,25,0,6);
    clear();
    ink(second,tint('#243ec1',-0.42),tint('#213abb',-0.4),12,0,6);
    wordInk(second,metal,'#f6ffff','#f6ffff',6);
    const x=-second.w*.7+second.w*1.4*clamp((t-.47)/1.42);
    const flare=c.createLinearGradient((x-second.x-60)/second.sx,0,(x-second.x+60)/second.sx,0);
    flare.addColorStop(0,'#ffffff00');
    flare.addColorStop(.52,'#ffffffd9');
    flare.addColorStop(1,'#ffffff00');
    ink(second,flare);
    c.restore();
    trail(Math.PI*(1-arc),Math.PI);
    if(ringEnabled && t>.49){
      c.rotate(tilt);
      cast(tint('#4e8cff',0),18);
      const size=(36+5*Math.sin(6*t))*ease((t-.49)/.19);
      star(radius*Math.cos(turn),height*Math.sin(turn),size,'#fff',.25,tint('#98eaff',0.5),2);
    }
    c.restore();
  }

  function rush(a,b,t){
    const first=type(cap(a),fonts[6],528,106,.5);
    const second=type(cap(b),fonts[6],580,124,.2);
    const u=ease((t-.42)/.23);
    const shadow='#0e0e10';
    c.save();
    c.rotate(-.075);
    c.transform(1,0,-.209,1,0,0);
    function line(f,x,y,bottom,k){
      c.save(); c.translate(x-(bottom?50:34)*(1-k),y);
      cast('#06041199',12,10);
      ink(f,shadow,shadow,19,-6,9);
      clear();
      const paint=gradient(f,[[0,tint('#ffbd38',0.45)],[.35,tint('#ff8627',0.15)],[.87,tint('#ff481a',-0.08)],[1,tint('#ff3e10',-0.15)]]);
      wordInk(f,paint,'#fffef8',shadow,10);
      if(streaksEnabled && bottom && f.text && k>.1){
        c.save();
        c.translate(-f.w*.5-22,-f.h*.5);
        c.scale(k,1);
        for(let i=0;i<3;i++){
          const ln=[56,71,41][i], y=f.h*[.27,.52,.76][i];
          path('M0 '+y+' l-'+ln+' 5 l'+ln+' 5 Z',i===1?'#fff':tint('#ff6114',0),shadow,3);
        }
        c.restore();
      }
      if(streaksEnabled && !bottom && f.text){
        // Stay beside the last visible glyph during both the slide and reveal.
        c.save(); c.translate(f.right+21,0);
        c.scale(ease((t-.17)/.17),1);
        for(const [offset,col] of [[0,tint('#ff5a16')],[25,tint('#ff7b20',.17)],[50,'#fffef8']]){
          c.fillStyle=col;
          c.fillRect(offset,-f.h*.5,15,f.h);
        }
        c.restore();
      }
      c.restore();
    }
    line(first,-37,-second.h/2-6,false,ease(t/.15));
    line(second,38,first.h/2+8,true,u);
    const flash=clamp((t-.61)/.36);
    if(streaksEnabled && !calm && second.text && flash>0&&flash<1){
      c.translate(-360+720*flash,first.h/2+second.h/2+17);
      path('M-138 1 L67 -4 L85 -4 L83 4 L-97 5 Z',tint('#ff520e',0));
    }
    c.restore();
  }

  function candy(a,b,t){
    c.wordSpacing='5px';
    const first=type(a,fonts[7],569,114,-1);
    const second=type(b,fonts[7],603,135,-1);
    const u=pop((t-.46)/.33);
    const berry='#38132e';
    const sticker=(pass)=>{
      for(const [f,x,y,rot,k,colors] of [
        [first,-17,-second.h/2-19,-.053,.88+.12*pop(t/.29),[[0,'#fffffd'],[1,'#fff5dc']]],
        [second,10,first.h/2+12,.027,.88+.12*u,[[0,tint('#ffe0ec',.77)],[.32,tint('#ffaddb',.4)],[.7,tint('#ff81be',.1)],[1,tint('#ff72b1')]]]
      ]){
        c.save(); c.translate(x,y);
        c.scale(k,k); c.rotate(rot);
        if(pass===0){
          cast('#1f061763',16,13);
          ink(f,'#fff','#fff',47,0,7);
        }
        if(pass===1)ink(f,berry,berry,31,0,9);
        if(pass===2){
          ink(f,berry,berry,25);
          ink(f,'#fff',null,0,0,-3);
          const pink=f===first ? [[0,tint('#ffe0ec',.77)],[1,tint('#ff72b1')]] : colors;
          wordInk(f,gradient(f,pink),f===first ? gradient(f,colors) : '#fff5ee',null,0,2);
        }
        c.restore();
      }
    };
    c.save(); c.translate(0,-8); c.rotate(-.048);
    for(let i=0;i<3;i++)sticker(i);
    const bounce=pop((t-.69)/.32);
    if(bounce>0){
      if(heartEnabled){
        c.save();
        c.translate(first.text ? first.w/2+42 : second.w/2,-second.h/2-71);
        c.rotate(.28+.07*Math.sin(t*5));
        c.scale(bounce,bounce);
        const heart='M0 37 C-11 24 -54 -1 -43 -28 Q-28 -56 -1 -26 C17 -60 59 -38 40 -7 Q32 11 0 37 Z';
        path(heart,'#fff','#fff',31);
        path(heart,tint('#ff569c'),berry,14);
        path('M-29 -17 Q-26 -26 -20 -24',null,'white',7);
        c.restore();
      }
      const xx=-second.w/2-24;
      star(xx,first.h/2+53,37*bounce,'#fff',-.2,'#fff',25);
      star(xx,first.h/2+53,37*bounce,'#ffdb54',-.2,berry,11);
    }
    c.restore();
  }

  const styles={neon_noir:neon,tape_cut:tape,lumiere:gold,orbit_chrome:orbit,redline:rush,candy_pop:candy};
  const sample={lines:['Die Stadt','leuchtet.'], starts:[0,.24,.52], start:0, end:2.4, split:2, highlight:2};

  // The second line starts its animation on the corresponding spoken word.
  // Warp the short intro, leaving the shape and timing of the accents intact.
  function draw(canvas, block, time, options){
    const {preset, color, size=24, showOrbit=true, showHeart=true, compact=false}=options;
    const {width,height,left=0,top:offsetY=0}=options.viewport || canvas;
    c=canvas.getContext('2d');
    c.setTransform(1,0,0,1,0,0);
    c.clearRect(0,0,canvas.width,canvas.height);
    if(!block || time<block.start || time>=block.end)return;
    const {start,end,starts,lines,split}=block;
    calm=options.longformMode ?? false;
    streaksEnabled=options.showStreaks ?? true;
    // Let a very short final word ride with its neighbours, never delaying
    // the next phrase. Longform makes the whole phrase readable at onset.
    const n=calm || end-time<=.18 ? starts.length : starts.filter(s=>s<=time).length;
    const index=block.highlight;
    // The top line is always neutral. Saved plans may still point there,
    // or have no keyword. In those cases use the lower line's own finish.
    const lineAccent=index===undefined || index<split;
    const spoken=index>=split && index<n && (time>=starts[index] || end-time<=.18);
    visible=[
      {count: Math.min(split,n),focus: -1},
      {count: Math.max(0,n-split),focus: lineAccent ? 'line' : spoken ? index-split : -1},
    ];
    const cue=starts[split];
    const elapsed=time-start;
    const tail=Math.max(.001,end-cue);
    const t=calm ? .84+elapsed*.45 : time<cue ? .51*elapsed/(cue-start) :
      .52+(time-cue)*Math.max(1,1.1/tail);
    const custom=color && color.toUpperCase()!==presets[preset].color;
    accent=custom ? color.slice(1).match(/../g).map(x=>parseInt(x,16)) : null;
    ringEnabled=showOrbit;
    heartEnabled=showHeart;
    const zone=options.zone || (width<height ? {side:.14,top:.1,bottom:.25} : {side:.07,top:.08,bottom:.1});
    const top=zone.top*height, bottom=(1-zone.bottom)*height;
    // The ink in the approved design fits a 776 x 436 region at 1080p.
    scale=compact ? Math.min(width/776,height/436) :
      Math.min(width*(1-2*zone.side)/776,height/(width<height?1920:1440),(bottom-top)/436)*clamp(size/24);
    extraWidth=compact || width<height ? 0 : Math.max(0,Math.min(640,width*(1-2*zone.side)/scale-776));
    const half=218*scale;
    const slot=block.slot || options.position;
    const center=slot==='top' ? top+half : slot==='middle' ? height*.5 : bottom-half;
    const y=compact ? height/2 : Math.max(top+half, Math.min(bottom-half,center));
    c.save();
    c.translate(width/2-left,y-offsetY);
    c.scale(scale,scale);
    c.beginPath(); c.rect(-388-extraWidth/2,-218,776+extraWidth,436); c.clip();
    c.lineJoin='round'; c.lineCap='round';
    const enter=(calm ? .85 : .7)+(calm ? .15 : .3)*ease(elapsed/.13);
    const fade=clamp((end-time)/Math.min((end-start)/3,calm ? .18 : .12));
    const leave=block.joined ? .88+.12*fade : .2+.8*fade*fade*(3-2*fade);
    c.globalAlpha=Math.min(enter,leave);
    styles[preset](lines[0],lines[1],t,false);
    c.restore();
  }
  return {draw,ready,presets,sample};
})();
