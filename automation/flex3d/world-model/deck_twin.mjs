// Embedded by deck_sync.package. Images stay beside the scene, never on geometry.
if(twin){
  const live=twin.mode==='live'
  document.body.className='twin'
  document.title=document.querySelector('h1').textContent='Flex · 三维现场'
  if(twin.pr&&twin.revision){
    const version=document.createElement('span')
    version.textContent='　PR #'+twin.pr+' · '+twin.revision.slice(0,7)
    version.style.cssText='font-size:16px;font-weight:600;color:var(--blue)'
    document.querySelector('h1').append(version)
  }
  $('source').textContent=live?'相机待机 · 点击连接后开始观测':frames[0]?.span_ms==null?('历史照片 · '+(frames[0]?.experiment||'未验证同步')):(frames[0]?.experiment||'现场采样回放 · 停留时间已缩短')
  const aside=document.querySelector('aside')
  aside.insertAdjacentHTML('afterbegin','<div id="photos"><button data-k="top">顶视</button><button data-k="side">右侧</button><button data-k="front">近景</button></div><div style="position:relative"><img hidden alt="同组相机原图" id="photo"><svg id="annotations" aria-hidden="true" style="position:absolute;inset:0;width:100%;height:100%;pointer-events:none"></svg></div>')
  $('tracks').insertAdjacentHTML('afterend','<div id="zones"></div>')
  const playbar=document.querySelector('.playback')
  playbar.hidden=live
  playbar.insertAdjacentHTML('afterend','<div id="options"><label><input type="checkbox" id="depth" checked> 立体匹配点</label><label><input type="checkbox" id="rings" checked> 孔心估计</label><label>对照对象 <select id="target"><option value="">选择物件</option></select></label><label>外形 <select id="choose"><option value="">自动匹配</option></select></label></div>')
  const notes=document.querySelectorAll('main>p')
  notes[0].textContent='蓝色点为多视角测得的变化区域，编号只供短时跟踪。金色为孔心估计。表中“待核”可能是移动或遮挡，“—”表示未确认。坐标以毫米计。'
  notes[1].textContent='拖动旋转，滚轮缩放。机身和固定模块用原模型作参照。孔阵可选原尺寸模型比对，型号与底面高度待核。'
  const catalog=twin.catalog||{}
  const shortName=spec=>spec.label.length>12&&spec.volume?spec.volume+' µL 架':spec.label
  const chosen=new Map()
  const selected=()=>current?.arrays?.find(g=>String(g.id)===$('target').value)
  $('options').insertAdjacentHTML('beforeend','<button id="confirm" disabled>确认并登记</button><span id="result" role="status"></span>')
  $('confirm').hidden=!live
  function options(){
    const g=selected()
    $('choose').replaceChildren(new Option('自动匹配',''))
    $('choose').disabled=!g
    if(g)for(const [name,spec] of Object.entries(catalog)){
      if(spec.cols===g.cols&&Math.abs(spec.size[2]+spec.support_mm-g.center[2])<=7)
        $('choose').add(new Option(spec.label,name))
    }
    $('choose').value=chosen.get($('target').value)||''
    $('confirm').disabled=!g||!$('choose').value
  }
  $('confirm').onclick=async()=>{
    const g=selected(),model=$('choose').value
    if(!model||!g)return
    try{
      const resp=await fetch('/confirm',{method:'POST',headers:{'X-View':'local'},body:JSON.stringify({id:g.id,model,stamp:current.time_ms})})
      if(!resp.ok)throw Error()
      chosen.delete(String(g.id))
      $('result').textContent='已登记 '+catalog[model].label+' · 仅确认当前跟踪对象'
      options()
    }catch{$('result').textContent='物件或画面已变化，请重新核对'}
  }
  const lid=view.geoms.find(g=>g.body_name==='mod1_detail_lid')
  if(lid){
    const node=holders.get(lid.body)
    const position=new THREE.Vector3().setFromMatrixPosition(node.matrix)
    node.matrix.makeTranslation(...position.toArray())
    node.matrixWorldNeedsUpdate=true
  }
  const boardShape=new THREE.BufferGeometry(), vertices=[],colors=[]
  for(let j=0;j<32;j++)for(let i=0;i<40;i++){
    const d=twin.pattern[j][i] ? .95 : .012
    for(const [u,v] of [[0,0],[0,1],[1,1],[1,1],[1,0],[0,0]]){
      vertices.push((i+u)/40-.5,(j+v)/32-.5,0)
      colors.push(d,d,d)
    }
  }
  boardShape.setAttribute('position',new THREE.Float32BufferAttribute(vertices,3))
  boardShape.setAttribute('color',new THREE.Float32BufferAttribute(colors,3))
  const board=new THREE.Mesh(boardShape,new THREE.MeshBasicMaterial({vertexColors:true,side:THREE.DoubleSide}))
  board.matrixAutoUpdate=false
  cloud.material.sizeAttenuation=false
  cloud.material.size=2
  cloud.material.color.setHex(0x4c92ed)
  cloud.material.toneMapped=false
  const holes=new THREE.Points(new THREE.BufferGeometry(),new THREE.PointsMaterial({color:0xffbc42,size:3.5,sizeAttenuation:false,toneMapped:false}))
  const patches=new THREE.Points(new THREE.BufferGeometry(),new THREE.PointsMaterial({color:0x096aff,size:4,sizeAttenuation:false,toneMapped:false}))
  const contours=new THREE.Points(new THREE.BufferGeometry(),new THREE.PointsMaterial({color:0x2f72d0,size:1.6,sizeAttenuation:false,toneMapped:false}))
  const corners=new THREE.Points(new THREE.BufferGeometry(),new THREE.PointsMaterial({color:0x005aea,size:5,sizeAttenuation:false,toneMapped:false,depthTest:false}))
  corners.renderOrder=5
  scene.add(board,holes,corners,contours,patches)
  // Reuse both colour and depth of the fixed CAD while the viewpoint stays
  // still. Moving observations continue to use actual 3D depth testing.
  for(const obj of [cloud,board,holes,corners,contours,patches])obj.layers.set(1)
  for(const obj of scene.children)if(obj.isLight)obj.layers.enable(1)
  function cadBuffer(){
    const buf=new THREE.WebGLRenderTarget(1,1,{type:THREE.HalfFloatType})
    buf.samples=2
    buf.depthTexture=new THREE.DepthTexture(1,1)
    return buf
  }
  let target=cadBuffer(),spare=null,spareView=''
  const backdrop=new THREE.Mesh(new THREE.PlaneGeometry(2,2),new THREE.ShaderMaterial({
    uniforms:{base:{value:target.texture},depth:{value:target.depthTexture}},
    vertexShader:'varying vec2 coord; void main(){coord=uv;gl_Position=vec4(position.xy,0.,1.);}',
    fragmentShader:`varying vec2 coord;
      uniform sampler2D base;
      uniform sampler2D depth;
      void main(){
        gl_FragDepth=texture2D(depth,coord).r;
        gl_FragColor=texture2D(base,coord);
        #include <tonemapping_fragment>
        #include <colorspace_fragment>
      }`
  }))
  backdrop.layers.set(1)
  backdrop.renderOrder=-100
  backdrop.frustumCulled=false
  let previousView='',cadPose=''
  if(renderer.extensions.has('EXT_color_buffer_float')){
    scene.add(backdrop)
    draw=cam=>{
      cam.updateMatrixWorld()
      const size=renderer.getDrawingBufferSize(new THREE.Vector2())
      const stamp=[cadPose,bin?.visible,size.x,size.y,...cam.matrixWorld.elements,...cam.projectionMatrix.elements,$('whole').getAttribute('aria-pressed')].join(',')
      if(stamp!==previousView){
        // A rigid grid can alternate between nearby fits. Keep one additional
        // exact colour/depth pair on small live canvases, never dynamic points.
        const cache=live&&size.x*size.y<=1500000
        const hit=cache&&spare&&stamp===spareView
        if(cache&&previousView){
          const old=target
          target=spare||cadBuffer()
          spare=old
          spareView=previousView
        }else if(!cache&&spare){
          spare.dispose()
          spare=null
          spareView=''
        }
        if(!hit){
          target.setSize(size.x,size.y)
          renderer.setRenderTarget(target)
          cam.layers.set(0)
          renderer.render(scene,cam)
          renderer.setRenderTarget(null)
        }
        backdrop.material.uniforms.base.value=target.texture
        backdrop.material.uniforms.depth.value=target.depthTexture
        previousView=stamp
      }
      cam.layers.set(1)
      renderer.render(scene,cam)
    }
  }else{
    draw=cam=>{cam.layers.enable(1);renderer.render(scene,cam)}
  }
  const metric=xyz=>xyz.map((v,i)=>(v+offset[i])/1000)
  // Operator-confirmed inventory. Camera evidence controls the removable layer.
  const inventory=twin.models

  const pieces=new Map()
  function part(name){
    if(!pieces.has(name)){
      const group=new THREE.Group()
      for(const p of inventory[name]){
        const geo=new THREE.BufferGeometry()
        geo.setAttribute('position',new THREE.Float32BufferAttribute(p.vertices,3))
        geo.setIndex(p.faces)
        geo.computeVertexNormals()
        const mat=new THREE.MeshStandardMaterial({color:new THREE.Color(...p.rgba.slice(0,3)),
          roughness:.42,metalness:p.rgba[0]>.4?.28:.08,side:THREE.DoubleSide})
        const mesh=new THREE.Mesh(geo,mat)
        group.add(mesh)
      }
      pieces.set(name,group)
    }
    return pieces.get(name).clone()
  }
  function attach(obj,xyz,dynamic){
    obj.position.set(...metric(xyz))
    if(dynamic)obj.traverse(o=>o.layers.set(1))
    scene.add(obj)
    return obj
  }
  let flat,bin,shaker
  const fixedNames={A1:'热循环',B1:'热循环',C1:'温控',D1:'热振荡',A3:'垃圾箱'}
  if(inventory?.trash&&inventory.heaterShakerModuleV1&&inventory.flat){
    bin=attach(part('trash'),[321.75,325,0],false)
    shaker=attach(part('heaterShakerModuleV1'),[64,43,18.95-68.275],false)
    flat=attach(part('flat'),[64,43,29.95],true)
    flat.add(new THREE.Mesh(new THREE.CylinderGeometry(.0028,.0028,.0004,24).rotateX(Math.PI/2),
      new THREE.MeshStandardMaterial({color:0x42464a})))
    flat.traverse(o=>o.layers.set(1))
    flat.visible=false
    $('depth').checked=false
    $('rings').checked=false
    $('choose').options[0].textContent='自动匹配'
    notes[0].textContent='蓝点为实测表面。虚线框仅有顶视轮廓。遮挡后重现的编号是推测，固定模块按已知布局显示。'
  }
  notes[1].textContent='拖动旋转，滚轮缩放。型号由物品库推断，架高可来自定义。手选仅作对照，≈ 表示按定义近似绘制。'
  const prototypes=new Map()
  function geometry(spec){
    if(spec.part)return part(spec.part)
    if(spec.body!=null){
      const obj=holders.get(spec.body).clone()
      obj.matrix.identity()
      obj.visible=true
      obj.matrixWorldNeedsUpdate=true
      return obj
    }
    // A JSON-only entry has no CAD. Show the measured footprint and
    // definition openings, never fabricating individual contents.
    const [w,h,z]=spec.size.map(v=>v/1000)
    const shape=new THREE.Shape()
    shape.moveTo(0,0);shape.lineTo(w,0);shape.lineTo(w,h);shape.lineTo(0,h);shape.closePath()
    for(const [x,y,d] of spec.wells)if(d>0){
      const hole=new THREE.Path()
      hole.absarc(x/1000,y/1000,d/2000,0,2*Math.PI,true)
      shape.holes.push(hole)
    }
    return new THREE.Mesh(new THREE.ExtrudeGeometry(shape,{depth:z,bevelEnabled:false,curveSegments:10}),
      new THREE.MeshStandardMaterial({color:new THREE.Color(...(spec.rgb||[.34,.46,.52]))}))
  }
  function follow(g,name,visible){
    const key=JSON.stringify([g.id,name])
    const spec=catalog[name]
    if(!active.has(key)){
      if(!prototypes.has(name))prototypes.set(name,geometry(spec))
      const obj=prototypes.get(name).clone()
      obj.position.set(...spec.origin.map(v=>v/1000))
      obj.updateMatrix()
      const group=new THREE.Group()
      group.add(obj)
      group.traverse(o=>o.layers.set(0))
      active.set(key,group)
      scene.add(group)
    }
    const obj=active.get(key)
    const [x,y,z]=g.center
    const p=metric([x,y,Math.max(z,-spec.origin[2])])
    const yaw=THREE.MathUtils.degToRad(((g.yaw+90)%180)-90)
    // Rigid fits fluctuate by a pixel or one 3 mm depth layer on a stationary
    // object. Compare against the *drawn* pose so slow motion accumulates.
    // Only the live CAD pass is stabilized. Points and measurements stay raw.
    const xy=Math.hypot(obj.position.x-p[0],obj.position.y-p[1])
    const dz=Math.abs(obj.position.z-p[2])
    const angle=Math.abs(obj.rotation.z-yaw)
    const immediate=!live||overrideCamera||!obj.userData.placed||
      xy>.005||dz>.004||angle>THREE.MathUtils.degToRad(2)
    // Nearby grid fits may alternate between two peaks. Require a persistent
    // change for a small adjustment. Large moves and disappearance are immediate.
    if(!immediate&&xy<=.0011&&dz<=.00301&&angle<=THREE.MathUtils.degToRad(1.1)){
      delete obj.userData.pending
    }else if(!immediate&&obj.userData.pending==null){
      obj.userData.pending=current.time_ms
    }else if(immediate||current.time_ms-obj.userData.pending>=120){
      obj.position.set(...p)
      obj.rotation.z=yaw
      obj.updateMatrixWorld(true)
      obj.userData.placed=true
      delete obj.userData.pending
    }
    visible.add(key)
  }
  const points=(obj,p)=>{
    obj.geometry.dispose()
    obj.geometry=new THREE.BufferGeometry()
    obj.geometry.setAttribute('position',new THREE.Float32BufferAttribute(p.flatMap(metric),3))
    obj.visible=p.length>0
  }
  let current=null,k='top',lastPose=null
  const stage=$('stage')
  stage.insertAdjacentHTML('beforeend','<img id="overlay" hidden alt="畸变校正后的同帧相机图"><div id="blend" hidden><span>三维</span><input id="alpha" aria-label="实拍占比" type="range" min="0" max="100" value="50"><span>实拍</span></div>')
  const optical=new THREE.PerspectiveCamera()
  function calibrated(){
    const {eye,R,f,px,py,width,height}=twin.comparison[k]
    const W=stage.clientWidth,H=stage.clientHeight
    const scale=Math.min(W/width,H/height)
    const rot=new THREE.Matrix4().makeBasis(...R.map((r,i)=>new THREE.Vector3(...r).multiplyScalar(i?-1:1)))
    optical.position.set(...metric(eye))
    optical.quaternion.setFromRotationMatrix(rot)
    const near=.01,far=8
    optical.projectionMatrix.set(
      2*f*scale/W,0,(width-2*px)*scale/W,0,
      0,2*f*scale/H,(2*py-height)*scale/H,0,
      0,0,-(far+near)/(far-near),-2*far*near/(far-near),
      0,0,-1,0)
    optical.projectionMatrixInverse.copy(optical.projectionMatrix).invert()
    optical.updateMatrixWorld()
    return optical
  }
  $('alpha').oninput=()=>{$('overlay').style.opacity=$('alpha').value/100}
  $('alpha').oninput()
  exitMatch=()=>{
    overrideCamera=null
    controls.enabled=true
    $('blend').hidden=$('overlay').hidden=true
  }
  if(twin.comparison){
    $('iso').insertAdjacentHTML('beforebegin','<button id="match">对齐核对</button>')
    $('match').onclick=()=>{
      angle('top')
      $('iso').setAttribute('aria-pressed','false')
      $('top').setAttribute('aria-pressed','false')
      $('match').setAttribute('aria-pressed','true')
      controls.enabled=false
      overrideCamera=calibrated
      image()
      render()
    }
  }
  function annotatePhoto(){
    const svg=$('annotations'),photo=$('photo')
    svg.replaceChildren()
    if(k!=='top'||photo.hidden||!current?.boxes?.length||!photo.naturalWidth)return
    const width=photo.naturalWidth,height=photo.naturalHeight
    svg.setAttribute('viewBox','0 0 '+width+' '+height)
    function add(tag,attrs){
      const el=document.createElementNS('http://www.w3.org/2000/svg',tag)
      for(const [key,value] of Object.entries(attrs))el.setAttribute(key,value)
      svg.append(el)
      return el
    }
    for(const {box,id,depth} of current.boxes){
      const [x,y,u,v]=box.map((a,i)=>a*(i%2?height:width))
      const fill=depth?'#145cdb':'#334155'
      add('rect',{x,y,width:u-x,height:v-y,fill:'none',stroke:'#fff','stroke-width':5,rx:3,'stroke-dasharray':depth?'none':'9 6'})
      add('rect',{x,y,width:u-x,height:v-y,fill:'none',stroke:fill,'stroke-width':2.8,rx:3,'stroke-dasharray':depth?'none':'9 6'})
      const ty=Math.max(0,y-23)
      add('rect',{x,y:ty,width:48,height:23,fill,rx:3})
      add('text',{x:x+4,y:ty+18,fill:'#fff','font-weight':700,'font-size':18}).textContent='#'+id
    }
  }
  $('photo').onload=annotatePhoto
  function image(){
    const aligned=overrideCamera&&current?.aligned?.[k]
    $('blend').hidden=$('overlay').hidden=!aligned
    if(aligned)$('overlay').src=aligned
    else $('overlay').removeAttribute('src')
    const src=current?.photos?.[k]
    $('photo').hidden=!src
    if(src)$('photo').src=src
    else $('photo').removeAttribute('src')
    annotatePhoto()
    for(const b of $('photos').children)b.setAttribute('aria-pressed',String(b.dataset.k===k))
  }
  for(const b of $('photos').children)b.onclick=()=>{k=b.dataset.k;image();render()}
  const slots=['A1','A2','A3','B1','B2','B3','C1','C2','C3','D1','D2','D3']
  const cells=slots.map(name=>{
    const el=document.createElement('span')
    $('zones').append(el)
    return el
  })
  // The watchdog can run immediately after a slow software WebGL draw.
  // Hide stale pixels and clear all observations immediately. Defer drawing
  // the empty stage briefly so an identical fresh pose can reuse the canvas.
  let pendingClear,drawnAt=0,drawnPatches=[]
  function stablePatches(items){
    if(items.length!==drawnPatches.length)return false
    if(items.length&&performance.now()-drawnAt>450)return false
    return items.every((g,i)=>{
      const old=drawnPatches[i]
      return old.id===g.id&&old.slot===g.slot&&
        Math.abs(old.supported-g.supported)<.2*g.supported&&
        g.center.every((x,n)=>Math.abs(old.center[n]-x)<=2)&&
        g.bbox&&old.bbox&&g.bbox.every((x,n)=>Math.abs(old.bbox[n]-x)<=3)
    })
  }
  const drawScene=draw
  draw=cam=>{
    clearTimeout(pendingClear)
    lastPose=null
    drawScene(cam)
    renderer.domElement.style.visibility=''
  }
  twinShow=(f,i,suspend=false)=>{
    const fresh=current!==f
    current=f
    image()
    if(i!=null){
      $('slider').value=i
      $('time').textContent=(f.span_ms==null?'':((f.time_ms-frames[0].time_ms)/1000).toFixed(1)+' 秒 · ')+(i+1)+' / '+frames.length
    }
    const pose=f?.board,grids=f?.arrays||[]
    const labels=new Map()
    for(const g of grids){
      const key=String(g.id)
      if(fresh&&g.reacquired&&chosen.delete(key))options()
      const spec=catalog[chosen.get(key)]
      if(spec&&(spec.cols!==g.cols||Math.abs(g.center[2]-spec.size[2]-spec.support_mm)>7))chosen.delete(key)
    }
    if(bin){
      const unchanged=slot=>!f?.changes?.[slot]||f?.changes?.[slot]==='restored'
      flat.visible=!!f&&unchanged('D1')
      bin.visible=unchanged('A3')
    }
    for(const g of grids){
      const preview=chosen.get(String(g.id))
      const name=preview||g.model
      if(name&&Object.hasOwn(catalog,name)){
        const spec=catalog[name]
        labels.set(g,(preview?'对照 ':g.status==='confirmed'?'确认 ':'')+shortName(spec)+(spec.wells&&spec.body==null?' ≈':''))
      }
    }
    board.visible=!!pose
    if(pose){
      board.matrix.makeBasis(...pose.rotation.map(a=>new THREE.Vector3(...a)))
      board.matrix.scale(new THREE.Vector3(pose.size[0]/1000,pose.size[1]/1000,1))
      board.matrix.setPosition(...metric(pose.center))
      board.matrixWorldNeedsUpdate=true
    }
    points(corners,pose?.points||[])
    points(cloud,$('depth').checked?f?.points_mm||[]:[])
    const surfaces=f?.surfaces||[]
    points(patches,surfaces.flatMap(g=>g.points_mm||[]))
    const centers=[],edgePoints=[],visible=new Set()
    const ids=grids.map(g=>String(g.id))
    const signature=grids.map(g=>[g.id,g.slot,g.cols,Math.round(g.center[2])].join('/')).join(',')
    const previous=$('target').value
    if(signature!==$('target').dataset.ids){
      $('target').dataset.ids=signature
      $('target').replaceChildren(new Option('选择物件',''))
      for(const g of grids)$('target').add(new Option(g.slot+' · #'+g.id,String(g.id)))
      $('target').value=ids.includes(previous)?previous:''
      for(const id of chosen.keys())if(!ids.includes(id))chosen.delete(id)
      options()
    }
    for(const g of grids){
      const [x,y,z]=g.center,n=g.cols,a=g.yaw*Math.PI/180
      const u=Math.cos(a),v=Math.sin(a)
      const model=chosen.get(String(g.id))||g.model
      const unresolved=!labels.has(g)
      const edges=($('depth').checked||unresolved)?g.edges||[]:[]
      for(let i=0;i<edges.length;i+=2)edgePoints.push([Math.round(x)+edges[i],Math.round(y)+edges[i+1],z])
      if(unresolved||$('rings').checked)for(const index of g.cells){
        const dx=(index%n+.5-n/2)*108/n,dy=(n/3-.5-Math.floor(index/n))*108/n
        centers.push([x+dx*u-dy*v,y+dx*v+dy*u,z+1])
      }
      if(labels.has(g))follow(g,model,visible)
    }
    for(const [key,obj] of active)if(!visible.has(key)){scene.remove(obj);active.delete(key)}
    // Reuse the precise mesh colour/depth pass while only sparse samples
    // change. Removal, rotation, model selection and position all invalidate it.
    cadPose=JSON.stringify([...active].map(([key,obj])=>[key,...obj.position.toArray(),obj.rotation.z]))
    points(contours,edgePoints)
    points(holes,centers)
    $('count').textContent=f?(f.points_mm.length+' 个匹配点'):''
    $('sync').textContent=f?(f.span_ms==null?'历史照片 · 未测同步差':'帧差 '+f.span_ms.toFixed(1)+' ms')+(f.hz?'　'+f.hz.toFixed(1)+' 组/秒':''):''
    $('tracks').textContent=pose?pose.slot+' 标定板 · '+pose.views+' 路定位':Object.keys(catalog).length?(f?'模型 '+labels.size+' 件 · 待认 '+(grids.length-labels.size)+' 件 · 未命名表面 '+surfaces.length+' 处':'等待相机观测'):'标定板未定位'
    $('events').textContent=pose?'X '+pose.center[0].toFixed(1)+'　Y '+pose.center[1].toFixed(1)+'　Z '+pose.center[2].toFixed(1)+'　'+pose.yaw.toFixed(1)+'°':''
    for(const [idx,name] of slots.entries()){
      const g=grids.find(h=>h.slot===name),change=f?.changes?.[name]
      const surface=f?.surfaces?.find(g=>g.slot===name)
      const outline=f?.outlines?.find(h=>h.slot===name)
      const region=f?.regions?.find(h=>h.slot===name)
      const obs=pose?.slot===name?'标定板':g?(labels.get(g)||'待认')+' #'+g.id:surface?(surface.provisional?'候选':'待认')+' #'+surface.id:outline?'顶视 #'+outline.id:region?'两路待核':f?.lost?.includes(name)?'不可见':null
      cells[idx].textContent=name+' '+(obs||({added:'新增?',cleared:'恢复空位',changed:'变化',restored:'恢复',uncertain:'待核'})[change]||(bin&&fixedNames[name])||'—')
      cells[idx].className=surface||outline||region||g&&!labels.has(g)?'check':g||pose?.slot===name?'found':change?'check':''
      cells[idx].title=region?'两路画面细节持续变化，深度未知':outline?'仅顶视可见，未测得新深度':surface?'可见表面估计位置 '+surface.center.map(v=>v.toFixed(1)).join(', ')+' mm':g?(catalog[g.model]?.label||'待认')+' · 支持 '+g.supported+' 个孔心，'+(g.height_source==='definition'?'模型顶面 ':'表面约 ')+g.center.join(', ')+' mm，长轴 '+g.yaw+'°':''
    }
    $('warn').textContent=f?(inventory?'位置为视觉估计 · 右侧第 3 列视野有限':visible.size?'原模型比对中 · 型号未确认':'空间初算 · 全台精度待复核'):''
    if(f?.views?.length===3)$('warn').textContent='三路定位 · 右侧对第三列覆盖有限'
    if(f?.views?.length===2)$('warn').textContent='双路定位 · '+(f.views.includes('side')?'近景':'右侧')+'未参与 · 不判移除'
    const updates=[
      ...surfaces.map(g=>g.slot+' #'+g.id+' · '+g.supported+' 个实测点'),
      ...(f?.tracking||[]).filter(g=>g.state==='missing').map(g=>'#'+g.id+' 暂不可见 · 上次在 '+g.last_slot),
      ...(f?.tracking||[]).filter(g=>g.state==='recovered').map(g=>'#'+g.id+' 恢复定位'),
      ...(f?.outlines||[]).map(g=>g.slot+' #'+g.id+' · 仅顶视可见'),
      ...(f?.regions||[]).map(g=>g.slot+' · 两路画面变化，深度未知'),
      ...[...grids,...surfaces].filter(g=>g.possible_return).map(g=>'可能是 #'+g.id+' 再次出现')
    ]
    if(updates.length)$('events').textContent+=updates.join('　')
    // Keep refreshing the real images and telemetry. A stationary CAD scene
    // needs a new GPU draw only when a pose, selection or overlay changes.
    if(suspend && lastPose!==null){
      renderer.domElement.style.visibility='hidden'
      pendingClear=setTimeout(render,250)
      return
    }
    clearTimeout(pendingClear)
    const stamp=live&&bin&&!pose&&labels.size===grids.length&&!$('depth').checked&&!$('rings').checked
      ? JSON.stringify([bin.visible,flat.visible,[...chosen],cadPose])
      : null
    // Re-draw moving observations immediately. Ignore sub-grid jitter on
    // stationary patches for a short interval. Orbit always uses fresh points.
    if(stamp===null||stamp!==lastPose||edgePoints.length||!stablePatches(surfaces)){
      render()
      drawnAt=performance.now()
      drawnPatches=surfaces
    }
    renderer.domElement.style.visibility=''
    lastPose=stamp
  }
  $('target').onchange=()=>{options();$('result').textContent=''}
  $('choose').onchange=()=>{
    chosen.set($('target').value,$('choose').value)
    $('confirm').disabled=!$('choose').value
    twinShow(current)
  }
  options()
  for(const id of ['depth','rings'])$(id).onchange=()=>twinShow(current)
  if(live){
    document.querySelector('nav').insertAdjacentHTML('afterbegin','<button id="run">连接相机</button>')
    let running=false,epoch=0,seq=-1,received=0
    function clear(message){
      if(current)twinShow(null,undefined,running)
      $('source').textContent=message
    }
    async function update(id){
      if(id!==epoch||!running)return
      try{
        const start=performance.now()
        const response=await fetch('/observe',{method:'POST',headers:{'X-View':'local','X-Seq':String(seq),'X-Overlay':overrideCamera?k:'none'},signal:AbortSignal.timeout(1400)})
        if(!response.ok)throw Error(response.status)
        const data=await response.json()
        if(id!==epoch)return
        if(data.wait)clear(data.wait)
        else if(data.frame){
          const age=data.age+performance.now()-start
          seq=data.seq
          if(age<500){
            received=performance.now()-age
            twinShow(data.frame)
            $('source').textContent='实时观测 · 本机处理 '+data.frame.compute_ms+' ms · 仅供观察'
          }else clear('数据已过期，等待同步')
        }
      }catch(e){if(id===epoch)clear('连接中断，正在重试')}
      if(id===epoch)setTimeout(()=>update(id),current?12:150)
    }
    function toggle(){
      running=!running
      $('run').setAttribute('aria-pressed',String(running))
      $('run').textContent=running?'停止观测':'连接相机'
      seq=-1
      epoch++
      if(running)update(epoch)
      else clear('观测已停止 · 无其他页面使用时相机稍后释放')
    }
    $('run').onclick=toggle
    // A slow GPU can deliver the watchdog just ahead of the response.
    // Label the last frame immediately and give the request a short grace
    // period. Explicit loss, stop and stale incoming data still clear at once.
    setInterval(()=>{
      if(!current)return
      const age=performance.now()-received
      if(age>620)clear('未收到新帧，已隐藏观测')
      else if(age>500){
        $('source').textContent='等待更新 · 显示上一帧'
        $('tracks').textContent='上一帧位置 · 待更新'
      }
    },60)
    document.addEventListener('visibilitychange',()=>{if(document.hidden&&running)toggle()})
    twinShow(null)
    if(location.hash==='#observe'&&!document.hidden)toggle()
  }
}
